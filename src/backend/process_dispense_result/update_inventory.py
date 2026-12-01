import hmac
import json
import os
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone
import smtplib
from email.message import EmailMessage

#who will recieve updates about empty cup/pod dispenser
RECIPIENTS = ["info@ds3.club", "vmoorkoth@ucsd.edu"]

#function to send email to emails about empty cup/pod
def send_refill_email(cups_remaining, pods_remaining):
    needs = []
    if cups_remaining == 0:
        needs.append("cups")
    if pods_remaining == 0:
        needs.append("pods")

    msg = EmailMessage()
    msg["Subject"] = f"Please refill: {' and '.join(needs)}"
    msg["From"] = os.environ["SMTP_USER"]
    msg["To"] = ", ".join(RECIPIENTS)
    msg.set_content(f"We're out of {' and '.join(needs)}. Please refill when you can.")

    #bounded timeout so a slow mail server can't hold the Lambda open
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as server:
        server.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        #set who is sending the email
        server.send_message(msg)

#supabase credentials and machine id
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY")
MACHINE_ID = os.environ.get("MACHINE_ID", "coffeevend_01")

#[AUTH] device credentials. each key may only report results for one machine and its own component(s);
#the test key only works for the isolated test machine. key values are never printed.
TEST_MACHINE_ID = os.environ.get("TEST_MACHINE_ID", "coffeevend_test")
DEVICE_KEYS = [
    ("cup", os.environ.get("DEVICE_KEY_CUP"), MACHINE_ID, ("cup",)),
    ("pod", os.environ.get("DEVICE_KEY_POD"), MACHINE_ID, ("pod",)),
    ("test", os.environ.get("DEVICE_KEY_TEST"), TEST_MACHINE_ID, ("cup", "pod")),
]
#while false, a missing or wrong key is only logged (staged rollout); set to true to reject
ENFORCE_DEVICE_KEYS = os.environ.get("COFFEEVEND_ENFORCE_DEVICE_KEYS", "false").strip().lower() == "true"


#[AUTH] returns (label, machine_id, components) for the key in the x-coffeevend-key header, or None
def find_device_key(event):
    headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
    given = headers.get("x-coffeevend-key") or ""
    for label, key, machine, components in DEVICE_KEYS:
        if key and given and hmac.compare_digest(given.encode(), key.encode()):
            return label, machine, components
    return None

#functions for response and requesting from supabase
def response(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


#function to request data from supabase
def supabase_request(path, method="GET", data=None):
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/{path}",
        data=json.dumps(data).encode("utf-8") if data is not None else None,
        method=method,
        headers={
            "apikey": SUPABASE_KEY,
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            raw = res.read().decode()
            return json.loads(raw) if raw else []

    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        print("Supabase said:", e.code, error_body)
        raise


def lambda_handler(event, context):
    try:
        #parsing json input and getting necessary parameters

        body = event.get("body")

        if isinstance(body, str) and body:
            params = json.loads(body)
        elif isinstance(body, dict):
            params = body
        else:
            params = event

        print("RESULT BODY:", params)

        job_id = params.get("job_id")
        component = params.get("component")
        status = params.get("status")
        attempts = params.get("attempts")
        reported_error = params.get("error_type")

        #checking that all variables are valid
        if job_id is None:
            return response(400, {"error": "job_id required"})

        if component not in ("cup", "pod"):
            return response(400, {"error": "component must be 'cup' or 'pod'"})

        if status not in ("success", "failed"):
            return response(400, {"error": "status must be 'success' or 'failed'"})

        if not isinstance(attempts, int) or attempts < 1 or attempts > 2:
            return response(400, {"error": f"{component} attempts must be 1 or 2"})

        if status == "success" and reported_error is not None:
            return response(
                400,
                {"error": "error_type must be null when status is success"}
            )

        #checking that error is valid
        if status == "failed" and reported_error not in (
            "dispense_failed",
            "sensor_failure",
            "motor_failure",
            "timeout"
        ):
            return response(
                400,
                {"error": "invalid error_type for failed dispense"}
            )

        #reject unknown keys before reading anything from supabase
        device_key = find_device_key(event)
        if device_key is None:
            print("AUTH dispense-result: missing or invalid device key")
            if ENFORCE_DEVICE_KEYS:
                return response(401, {"recorded": False, "error": "unauthorized"})

        #getting DispenseEvents table and all necessary columns
        events = supabase_request(
            f"DispenseEvents"
            f"?id=eq.{job_id}"
            f"&select=id,purchase_id,machine_id,dispense_status,"
            f"cup_status,pod_status,"
            f"cup_job_status,pod_job_status,"
            f"cup_attempts,pod_attempts"
        )

        #checking events is valid
        if not events:
            return response(
                404,
                {"error": f"unknown job_id {job_id}"}
            )

        #row is first row in DispenseEvents that has an id that matches job_id
        row = events[0]

        #getting purchase and machine id; making sure machine_id is whatever's in the supabase or the env variable 
        purchase_id = row["purchase_id"]
        machine_id = row.get("machine_id") or MACHINE_ID

        #making sure the key must belong to this job's machine and to the component being reported
        if device_key is not None:
            key_label, key_machine, key_components = device_key
            if key_machine != machine_id or component not in key_components:
                print(f"AUTH dispense-result: {key_label} key not allowed for {component} on this machine")
                if ENFORCE_DEVICE_KEYS:
                    return response(403, {"recorded": False, "error": "unauthorized"})
            else:
                print(f"AUTH dispense-result: ok ({key_label})")

        component_job_column = f"{component}_job_status"

        print("CURRENT EVENT:", row)
        print("COMPONENT JOB STATE:", row.get(component_job_column))

        #preventing duplicate purchase
        current_component_job_status = row.get(component_job_column)

        #making sure that if current job status is either completed or failed, it just immediately sends a failed response with current dispense status
        if current_component_job_status in ("Completed", "Failed"):
            return response(
                200,
                {
                    "recorded": False,
                    "dispense_status": row.get("dispense_status"),
                },
            )

        #if status is not currently dispensing, makes sure that it returns an error because it should be dispensing while both components are dispensing
        if current_component_job_status != "Dispensing":
            return response(
                409,
                {
                    "recorded": False,
                    "error": f"{component} component is not currently dispensing",
                    "component_job_status": current_component_job_status,
                },
            )

        now = datetime.now(timezone.utc).isoformat()

        #updating all related fields for component (pod/cup) and printing the update that occured; updating it in supabase
        component_final_job_status = (
            "Completed" if status == "success" else "Failed"
        )

        update = {
            f"{component}_status": status,
            f"{component}_attempts": attempts,
            f"{component}_job_status": component_final_job_status,
            "updated_at": now,
        }

        if status == "failed":
            update["error_type"] = reported_error

        print("COMPONENT UPDATE:", update)

        #only records the result if this component is still dispensing and the job is still active,
        #so a duplicate or late submission can't overwrite a final result or decrement inventory again
        recorded_rows = supabase_request(
            f"DispenseEvents?id=eq.{job_id}"
            f"&{component_job_column}=eq.Dispensing"
            f"&dispense_status=in.(Authorized,Dispensing)",
            method="PATCH",
            data=update,
        )

        if not recorded_rows:
            return response(
                200,
                {
                    "recorded": False,
                    "dispense_status": row.get("dispense_status"),
                },
            )

        #if the dispense worked, updates supabase inventory
        #if supabase doesn't correctly update the inventory, it'll return false and susbsequently return an error
        if status == "success":
            encoded_machine_id = urllib.parse.quote(machine_id, safe="")

            if component == "cup":
                inventory_column = "cups_remaining"
            else:
                inventory_column = "pods_remaining"

            inventory_rows = supabase_request(
                f"CoffeeInventory"
                f"?machine_id=eq.{encoded_machine_id}"
                f"&select={inventory_column}"
            )

            if not inventory_rows:
                return response(
                    404,
                    {"error": f"unknown machine_id {machine_id}"}
                )

            #prints current component count and then updates it in supabase
            current_count = inventory_rows[0][inventory_column]

            print(
                "INVENTORY:",
                inventory_column,
                current_count,
                "->",
                max(0, current_count - 1),
            )

            supabase_request(
                f"CoffeeInventory?machine_id=eq.{encoded_machine_id}",
                method="PATCH",
                data={
                    inventory_column: max(0, current_count - 1),
                    "updated_at": now,
                },
            )

        #reads the updated supabase to later check if both the cup and pods are done dispensing
        updated_events = supabase_request(
            f"DispenseEvents"
            f"?id=eq.{job_id}"
            f"&select=cup_status,pod_status,"
            f"cup_job_status,pod_job_status,dispense_status"
        )

        updated = updated_events[0]

        cup_job_status = updated.get("cup_job_status")
        pod_job_status = updated.get("pod_job_status")

        cup_status = updated.get("cup_status")
        pod_status = updated.get("pod_status")

        print("AFTER COMPONENT RESULT:", updated)

        #if one component is still unfinished, it'll return that the the dispense_status is still Dispensing
        cup_finished = cup_job_status in ("Completed", "Failed")
        pod_finished = pod_job_status in ("Completed", "Failed")

        if not (cup_finished and pod_finished):
            return response(
                200,
                {
                    "recorded": True,
                    "dispense_status": "Dispensing",
                },
            )

        #checks if both components successfully dispensed, both failed; from there it sets the overall_status and error type depending on if both failed or if only one succeeded
        both_ok = (
            cup_job_status == "Completed"
            and pod_job_status == "Completed"
            and cup_status == "success"
            and pod_status == "success"
        )

        both_failed = (
            cup_job_status == "Failed"
            and pod_job_status == "Failed"
        )

        if both_ok:
            overall_status = "Completed"
            error_type = None

        elif both_failed:
            overall_status = "Failed"
            error_type = "both_failed"

        else:
            overall_status = "Failed"
            error_type = "partial_dispense"

        #finalizes DispenseEvents row and sets the dispense_status to the status in the code above; also sets error type and completed_at/updated_at columns
        #[FIX] only finalizes a job that is still active. if the cup and pod results arrive together, only the
        #request that actually finalizes the job marks the purchase and sends the email
        finalized_rows = supabase_request(
            f"DispenseEvents?id=eq.{job_id}&dispense_status=in.(Authorized,Dispensing)",
            method="PATCH",
            data={
                "dispense_status": overall_status,
                "error_type": error_type,
                "completed_at": now,
                "updated_at": now,
            },
        )

        if not finalized_rows:
            return response(
                200,
                {
                    "recorded": True,
                    "dispense_status": overall_status,
                },
            )

        #if both statuses are a success, marks the status as delivered and then sends response of the overall status
        #this now runs before the refill email, only changes a purchase that is still Ordered, and checks that it worked
        if both_ok:
            delivered_rows = supabase_request(
                f"Purchases?id=eq.{purchase_id}&status=eq.Ordered",
                method="PATCH",
                data={
                    "status": "Delivered"
                },
            )
            if not delivered_rows:
                print(f"RECONCILE: purchase {purchase_id} was not Ordered, so it was not marked Delivered")

        #checks that if there are no more cups or pods left, it sends the refill email
        #reads the real counts first (cups_remaining/pods_remaining were never defined), skips the test
        #machine, and keeps any email problem from changing the result above
        try:
            encoded_machine_id = urllib.parse.quote(machine_id, safe="")
            inventory_rows = supabase_request(
                f"CoffeeInventory"
                f"?machine_id=eq.{encoded_machine_id}"
                f"&select=cups_remaining,pods_remaining"
            )
            if inventory_rows and machine_id != TEST_MACHINE_ID:
                cups_remaining = inventory_rows[0]["cups_remaining"]
                pods_remaining = inventory_rows[0]["pods_remaining"]
                if cups_remaining == 0 or pods_remaining == 0:
                    send_refill_email(cups_remaining, pods_remaining)
        except Exception as e:
            print(f"Refill email not sent: {type(e).__name__}")

        return response(
            200,
            {
                "recorded": True,
                "dispense_status": overall_status,
            },
        )

    #error handling
    except json.JSONDecodeError:
        return response(400, {"error": "invalid JSON body"})

    except urllib.error.HTTPError as e:
        print(f"Supabase HTTP error: {e.code}")
        return response(
            500,
            {
                "recorded": False,
                "error": "Supabase request failed",
            },
        )

    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}")
        return response(
            500,
            {
                "recorded": False,
                "error": "Internal server error",
            },
        )