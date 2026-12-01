const int ledPin = 11;       // LED connected to digital pin 11
const int ldrPin = A0;       // Photoresistor voltage divider on A0
const int triggerThreshold = 100; // Print message if light drops below this value

bool cupAlreadyDetected = false; // Prevents message spamming while blocked

void setup() {
  Serial.begin(9600);
  pinMode(ledPin, OUTPUT);
  digitalWrite(ledPin, HIGH); // Keep the LED permanently on
  Serial.println("--- High-Speed LDR Polling Started ---");
}

void loop() {
  int currentLight = analogRead(ldrPin); // Polls as fast as possible

  // Check if the light level drops below 100
  if (currentLight < triggerThreshold) {
    if (!cupAlreadyDetected) {
      Serial.print("CONFIRMED: Cup passed! Light level dropped to: ");
      Serial.println(currentLight);
      cupAlreadyDetected = true; // Lock out until the cup clears
    }
  } 
  else {
    // Reset the trigger once the cup has cleared and light returns above 100
    if (cupAlreadyDetected) {
      cupAlreadyDetected = false;
      Serial.println("Tunnel clear. Ready for next cup.");
    }
  }
}