/*
  voa_sweep.ino: slow stepped sweep of the VOA drive, for reading the optical
  attenuation by hand on a power meter. Safe with the VOA connected: the drive
  is D9 PWM -> RC filter -> buffer, and it can never exceed the 5V pin (about
  5 V), below the VOA's 6.5 V absolute maximum.

  Same Timer1 10-bit fast PWM (15.625 kHz) as firmware/voa_player. Level n of
  1024 gives n/1024 of the 5V pin; n = 0 disconnects the timer (a true 0 V).

  Sweep: 0 V to 5 V in 0.25 V steps (21 steps), HOLD_MS per step, then back
  to 0 V and repeat. The VOA is a bright type, so 0 V is the most light and
  the power should fall as the voltage rises.
    D8 and the on-board LED (D13) are HIGH during the 0 V step, so you can see
    where the sweep starts.

  Serial at 115200 baud, line ending "Newline" (it also prints each step):
    p          pause or resume on the current step
    r          restart the sweep at 0 V
    0 to 100   hold that percentage of the 5V pin (pauses the sweep)
*/

const uint8_t PWM_PIN = 9;     // OC1A
const uint8_t SYNC_PIN = 8;
const uint8_t LED = 13;

const uint8_t STEPS = 21;               // 0, 5, 10 ... 100 % of the 5V pin
const uint32_t HOLD_MS = 10000;         // 10 s per step: time to read and write down the meter

uint8_t step = 0;
bool paused = false;
uint32_t stepStart = 0;
char line[8];
uint8_t lineLen = 0;

void setLevel(uint16_t n) {
  if (n > 1024) n = 1024;
  if (n == 0) {
    TCCR1A &= ~_BV(COM1A1);
    digitalWrite(PWM_PIN, LOW);
  } else {
    OCR1A = n - 1;
    TCCR1A |= _BV(COM1A1);
  }
}

uint16_t percentToLevel(uint8_t pct) {
  return (uint16_t)(((uint32_t)pct * 1024 + 50) / 100);
}

void printVolts(uint8_t pct) {
  // Nominal volts for a 5.00 V pin: pct * 0.05
  Serial.print(pct / 20);
  Serial.print('.');
  uint8_t hundredths = (pct % 20) * 5;
  if (hundredths < 10) Serial.print('0');
  Serial.print(hundredths);
  Serial.print(F(" V"));
}

void enterStep(uint8_t s) {
  step = s;
  stepStart = millis();
  uint8_t pct = s * 5;
  setLevel(percentToLevel(pct));
  digitalWrite(SYNC_PIN, s == 0 ? HIGH : LOW);
  digitalWrite(LED, s == 0 ? HIGH : LOW);
  Serial.print(F("Step "));
  Serial.print(s + 1);
  Serial.print(F(" of "));
  Serial.print(STEPS);
  Serial.print(F(": "));
  printVolts(pct);
  Serial.println(F(" (nominal; x 5V-pin/5.00)"));
}

void handleLine() {
  line[lineLen] = '\0';
  if (lineLen == 0) return;
  char c = line[0];
  if (c == 'p' || c == 'P') {
    paused = !paused;
    if (!paused) stepStart = millis();
    Serial.println(paused ? F("Paused") : F("Resumed"));
    return;
  }
  if (c == 'r' || c == 'R') {
    paused = false;
    Serial.println(F("Restart"));
    enterStep(0);
    return;
  }
  int pct = atoi(line);
  if (pct < 0 || pct > 100 || (pct == 0 && c != '0')) {
    Serial.println(F("Type p, r, or 0 to 100"));
    return;
  }
  paused = true;
  setLevel(percentToLevel(pct));
  Serial.print(F("Holding "));
  Serial.print(pct);
  Serial.println(F(" % of the 5V pin (paused; r to restart the sweep)"));
}

void setup() {
  pinMode(SYNC_PIN, OUTPUT);
  pinMode(LED, OUTPUT);
  pinMode(PWM_PIN, OUTPUT);
  digitalWrite(PWM_PIN, LOW);
  TCCR1A = _BV(WGM11) | _BV(WGM10);  // Fast PWM, 10-bit (with WGM12)
  TCCR1B = _BV(WGM12) | _BV(CS10);   // 16 MHz / 1024 = 15.625 kHz
  OCR1A = 0;
  setLevel(0);

  Serial.begin(115200);
  Serial.println(F("voa_sweep: 0 to 5 V in 0.25 V steps, 10 s each"));
  enterStep(0);
}

void loop() {
  while (Serial.available() > 0) {
    char ch = (char)Serial.read();
    if (ch == '\n' || ch == '\r') {
      handleLine();
      lineLen = 0;
    } else if (lineLen < sizeof(line) - 1) {
      line[lineLen++] = ch;
    }
  }
  if (paused) return;
  if (millis() - stepStart >= HOLD_MS) {
    enterStep((step + 1) % STEPS);
  }
}
