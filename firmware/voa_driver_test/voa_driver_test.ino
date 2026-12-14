/*
  voa_driver_test.ino: bench test for the VOA driver (D9 PWM -> RC filter ->
  LM358 follower -> 2N2222 emitter follower -> VOA Positive). Run it with the
  100 ohm dummy load in place of the VOA, never with the VOA connected.

  It uses exactly the same Timer1 10-bit fast PWM (15.625 kHz) as
  firmware/voa_player, so it exercises the real output path. Level n = 0 to
  1024 gives n/1024 of the 5V pin; n = 0 disconnects the timer so D9 is a
  true 0 V. The output can never exceed the 5V pin.

  Default: a repeating 2.000 s cycle
    0.0 to 1.2 s  staircase 0, 20, 40, 60, 80, 100 % (about 0, 1, 2, 3, 4, 5 V),
                  200 ms per step. D8 is HIGH for the whole staircase.
    1.2 to 2.0 s  square wave 20 % <-> 80 % (about 1 V <-> 4 V), 25 Hz
                  (20 ms per half), to show the step response. D8 is LOW.
  Trigger the scope on the D8 rising edge.

  Serial monitor at 115200 baud, line ending "Newline":
    0 to 100   hold that percentage of the 5V pin (for multimeter checks)
    c          go back to the cycle
*/

const uint8_t PWM_PIN = 9;     // OC1A
const uint8_t SYNC_PIN = 8;

const uint16_t STAIR[] = {0, 205, 410, 614, 819, 1024};   // 0..100 % in 20 % steps
const uint8_t STAIR_STEPS = 6;
const uint32_t STEP_MS = 200;
const uint32_t STAIR_MS = STAIR_STEPS * STEP_MS;          // 1200 ms
const uint32_t CYCLE_MS = 2000;
const uint32_t SQUARE_HALF_MS = 20;                       // 25 Hz
const uint16_t SQUARE_LO = 205, SQUARE_HI = 819;          // 20 % and 80 %

bool cycling = true;
uint32_t cycleStart = 0;
int16_t lastLevel = -1;
char line[8];
uint8_t lineLen = 0;

void setLevel(uint16_t n) {
  if (n > 1024) n = 1024;
  if ((int16_t)n == lastLevel) return;
  lastLevel = n;
  if (n == 0) {
    TCCR1A &= ~_BV(COM1A1);          // Disconnect the timer, hold D9 low
    digitalWrite(PWM_PIN, LOW);
  } else {
    OCR1A = n - 1;                   // OCR1A = 1023 is 100 % duty
    TCCR1A |= _BV(COM1A1);
  }
}

void startCycle() {
  cycling = true;
  cycleStart = millis();
  Serial.println(F("Cycling: staircase 0-100 % (D8 high), then 1 V <-> 4 V square at 25 Hz (D8 low)"));
}

void handleLine() {
  line[lineLen] = '\0';
  if (lineLen == 0) return;
  if (line[0] == 'c' || line[0] == 'C') {
    startCycle();
    return;
  }
  int pct = atoi(line);
  if (pct < 0 || pct > 100 || (pct == 0 && line[0] != '0')) {
    Serial.println(F("Type 0 to 100 to hold a level, or c to cycle"));
    return;
  }
  cycling = false;
  digitalWrite(SYNC_PIN, LOW);
  uint16_t n = (uint16_t)(((uint32_t)pct * 1024 + 50) / 100);
  setLevel(n);
  Serial.print(F("Holding "));
  Serial.print(pct);
  Serial.print(F(" % (level "));
  Serial.print(n);
  Serial.println(F("/1024). Expect that fraction of the 5V pin at VOA Positive."));
}

void setup() {
  pinMode(SYNC_PIN, OUTPUT);
  digitalWrite(SYNC_PIN, LOW);
  pinMode(PWM_PIN, OUTPUT);
  digitalWrite(PWM_PIN, LOW);
  TCCR1A = _BV(WGM11) | _BV(WGM10);  // Fast PWM, 10-bit (with WGM12)
  TCCR1B = _BV(WGM12) | _BV(CS10);   // No prescaler: 16 MHz / 1024 = 15.625 kHz
  OCR1A = 0;
  setLevel(0);

  Serial.begin(115200);
  Serial.println(F("voa_driver_test: dummy load only, not the VOA"));
  startCycle();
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

  if (!cycling) return;

  uint32_t t = (millis() - cycleStart) % CYCLE_MS;
  if (t < STAIR_MS) {
    digitalWrite(SYNC_PIN, HIGH);
    setLevel(STAIR[t / STEP_MS]);
  } else {
    digitalWrite(SYNC_PIN, LOW);
    uint32_t s = t - STAIR_MS;
    setLevel(((s / SQUARE_HALF_MS) & 1) ? SQUARE_LO : SQUARE_HI);
  }
}
