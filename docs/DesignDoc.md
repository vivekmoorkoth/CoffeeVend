# CoffeeVend Design Document

## Overview

CoffeeVend is a cloud-connected coffee vending machine built by DS3 at UC San Diego. A member redeems DS3 points for a coffee on the DS3 website. The machine then dispenses a cup and a coffee pod, and the website shows live progress and the final outcome.

The project is a software and hardware system rather than a data analysis project. It combines a web front end, a Supabase backend (database and Edge Function), AWS API Gateway and Lambda functions, and two Arduino Uno Q controllers that run the physical mechanisms. It also produces data about every dispense, such as attempts, errors and latency.

## Customer Identification & Problem Statement

**Customer:** DS3 members, who earn points by attending club meetings, and the DS3 officers who run the club.

**Problem:** Members had no use for their DS3 points. Without a reward that feels worth earning, there is little reason to come to more club meetings.

**Why it matters:** Offering coffee as something interesting to spend points on turns points into a real reward, which gives members a reason to participate.

**Success looks like:**

- A member can redeem points for a coffee without anyone staffing the machine.
- Every redemption ends in a coffee, or in a recorded failure with a full points refund.
- Points are never deducted twice for the same redemption.
- The team can see what happened in every dispense and debug failures.

## Background Research and Related Work

CoffeeVend is built from existing cloud and hardware tools rather than a new method. The design choices follow their documentation.

- **AWS Lambda** runs the dispense logic as short-lived functions without managing servers. [What is AWS Lambda?](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html)
- **Amazon API Gateway (HTTP API)** exposes the Lambda functions as web routes. [Develop HTTP APIs in API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop.html)
- **Supabase** provides the PostgreSQL database, authentication (JWT), database functions (RPC) and Edge Functions. [Supabase Data REST API](https://supabase.com/docs/guides/api)
- **Adafruit GC9A01A round display** is driven from an Arduino Uno for the machine's status screen. [Adafruit 1.28" 240x240 Round TFT LCD](https://learn.adafruit.com/adafruit-1-28-240x240-round-tft-lcd/arduino)

The `Purchases` and `Items` tables, and the DS3 website, already existed as part of the overall store architecture. CoffeeVend adds the redemption flow, the dispense jobs and the machine on top of them.

## Goals

- Let a member redeem DS3 points for a coffee from the DS3 website.
- Dispense one cup and one pod per successful redemption.
- Never deduct points twice for one redemption, and refund points in full when a redemption definitively fails.
- Allow only one active dispense job per machine.
- Track the cup and the pod separately so that a partial failure is visible.
- Show the member live progress and the final outcome on the website and on the machine's display.
- Record enough data (attempts, errors, timestamps, latency) to measure reliability.

## Non-Goals

- Payments with real money.
- Support for more than one machine.
- A public API for people outside DS3.
- Notifications for low stock.

## System Architecture

![System architecture](Design%20Doc.png)

The diagram has two parts, authorizing the dispense and dispensing and reporting. The colors show where each part runs: blue is member-facing (DS3 website), green is Supabase, orange is AWS (API Gateway and Lambda), purple is the Uno Q controllers, and yellow is the physical hardware.

For DinoCage, the website and the Edge Function run locally. Supabase and AWS remain cloud-hosted.

### Components

| Component | Role |
| --- | --- |
| DS3 website | Member redeems coffee and sees live status |
| Edge Function `coffeevend-redeem` | Authenticates the member, deducts points and creates the purchase, and starts the dispense |
| `process_dispense` (Lambda) | Validates the purchase, checks inventory, and authorizes a dispense job |
| Cup and pod Uno Q controllers | Poll for work, claim their component job, run the mechanism, verify with sensors, and report |
| `process_dispense_result` (Lambda) | Records each component result, deducts inventory, and finalizes the purchase |
| Supabase | Stores purchases, items, dispense events and inventory |
| Machine display | Shows an idle screen, a looping animation while dispensing, then success or failure |

### API routes

| Route | Called by | Purpose |
| --- | --- | --- |
| `POST /dispense` | Edge Function | Start a dispense job for a purchase |
| `GET /dispense-job` | Cup and pod controllers | Get and claim pending work for a component |
| `POST /dispense-result` | Cup and pod controllers | Report `job_id`, component, status, attempts and `error_type` |
| `GET /display-state` | Machine display | Return `idle`, `dispensing`, `success` or `failed` |

## Data Sources

All data is created by the system itself when members redeem coffee. Nothing is scraped, and the data is private to DS3. It is stored in Supabase (PostgreSQL), and the Lambda functions read and write it through the Supabase REST API.

`Purchases` and `Items` already existed as part of the overall store architecture. `DispenseEvents` and `CoffeeInventory` were created by our team for this project.

| Table | Status | Contents |
| --- | --- | --- |
| `Purchases` | Existing | One row per redemption, starting at `Ordered` |
| `Items` | Existing | The products members can redeem |
| `DispenseEvents` | New | One row per dispense job |
| `CoffeeInventory` | New | Remaining cups and pods per machine |

**`DispenseEvents` fields:** `cup_attempts`, `pod_attempts`, `created_at`, `updated_at`, `authorized_at`, `started_at`, `completed_at`, `cup_job_status`, `pod_job_status`, `dispense_latency_ms`, `cup_started_at`, `pod_started_at`, `error_type`.

**`CoffeeInventory` fields:** `machine_id`, `cups_remaining`, `pods_remaining`, `created_at`, `updated_at`.

Known quality concerns: timestamps are stored in UTC, and the inventory counts must be filled in by hand when the machine is restocked.

### Job outcomes

| Outcome | Job status | Inventory | Member |
| --- | --- | --- | --- |
| Both parts succeed | `Completed` | One cup and one pod deducted | Purchase finalized |
| One part fails | `Failed` (`partial_dispense`) | Only the part that worked is deducted | Points refunded in full |
| Both parts fail | `Failed` (`both_failed`) | No change | Points refunded in full |

## Execution Flow

### Authorize the dispense

1. The member redeems a coffee on the DS3 website.
2. The website sends a redemption request to the Edge Function `coffeevend-redeem`.
3. The Edge Function authenticates the member using their Supabase JWT.
4. It invokes a database RPC that deducts the points and creates a purchase with status `Ordered`. This step is atomic, and a duplicate redemption request cannot deduct points twice.
5. It sends the purchase ID to AWS with `POST /dispense` through API Gateway.
6. `process_dispense` validates the purchase, checks inventory and checks that the machine is not busy. Only one active dispense job is allowed per machine. If everything passes, it creates a job with cup, pod and overall status `Authorized`.
7. If authorization is rejected, the Edge Function cancels the purchase and refunds the points.
8. The cup and pod controllers poll `GET /dispense-job` and claim their component jobs. The claim is a conditional update, so exactly one caller can take each part.

### Dispense and report

1. Each dispenser works independently. Its mechanism makes up to two physical attempts, and sensors verify that the item was dispensed.
2. Each controller reports its final result with `POST /dispense-result` (status, attempts, `error_type`).
3. `process_dispense_result` records the component result, deducts inventory for a part that succeeded, and finalizes the purchase (Completed or Failed). When both parts have reported, it closes the job.
4. Supabase is updated: inventory (cup and pod), dispense events, purchase status, and a points refund if the redemption failed.
5. The DS3 website polls Supabase through an RPC every 2 seconds to show live progress and the final outcome.

If an HTTP result submission fails, the controller retries the submission without physically dispensing again. Repeated reports for the same job are ignored.

### Testing

Postman stood in for the website and the controllers. We also used CloudWatch logs, a test purchase, a mock database, and a simulated-state file for the display. In physical testing, we ran about 57 cup trials and 53 pod trials with a success rate of about 83%.

## Security and Configuration

- **Member authentication:** the Edge Function authenticates members using their Supabase JWT.
- **Machine authentication:** AWS endpoints require the `x-coffeevend-key` header. There are separate keys for the server, the cup controller and the pod controller.
- **Secrets:** Supabase and AWS keys are stored in environment variables (for example in the Lambda configuration and in a local `.env` file), never in code. `.env` files are not committed to GitHub. Use `.env.example` as the template.
- **Environments:** development and production use separate Supabase projects. Work is merged into `dev`, never straight to `main`.
- **Input checks:** the Lambdas validate inputs before they enter a database query, and crashes are turned into clean error responses.
- **Hosting:** for DinoCage, the website and Edge Function run locally, and Supabase and AWS stay cloud-hosted.

## Risks and Mitigations

| Risk | Mitigation |
| --- | --- |
| A member is charged twice for one redemption | Duplicate redemption requests cannot deduct points twice, because purchase creation and point deduction are one atomic step |
| A dispense fails or is partial | Cup and pod are tracked separately, each makes up to two attempts, and a definitive failure gets a full points refund |
| The same job is dispensed twice | Claiming a job is a conditional update, only one active job is allowed per machine, and repeat results are ignored |
| A result upload fails because of the network | The controller retries the HTTP submission without dispensing again |
| Lambda result processing is interrupted halfway | Purchase creation and refunds are atomic, but result processing still uses separate database operations, so a stuck job needs a timeout (next step) |
| Someone calls the machine endpoints without permission | `x-coffeevend-key` header with separate server, cup and pod keys |
| Physical hardware is unreliable (about 83% trial success) | Two attempts per part, sensor verification, and recorded `error_type` values to find the weak points |
| Limited time and materials | 3D printing time and material cost limited how many trials we could run, so we prioritized the core dispense flow |
| Secrets are committed by accident | Keys live in environment variables, and `.env` files are kept out of GitHub |

## Rollout Plan

1. **Validate in dev:** test the full flow on the DS3 dev site with the dev Supabase project (redeem, both controllers receive jobs, dispense, retries, partial failures and refunds).
2. **Finish the hardware:** complete the physical assembly for the showcase and restock the inventory counts.
3. **Pull request:** merge changes into `dev` through a pull request, and have the team lead review before anything reaches `main`.
4. **Showcase:** present CoffeeVend at the DS3 showcase and run live redemptions.
5. **Next steps:** add a unique index on active jobs so the database refuses duplicates, add a timeout for stuck jobs, and add low-stock notifications.
