#include <PubSubClient.h>
#include <WiFi.h>
#include <esp_task_wdt.h>

// =====================================================
// KONFIGURASI WI-FI
// =====================================================
const char* WIFI_SSID = "";
const char* WIFI_PASS = "";

// =====================================================
// KONFIGURASI MOSQUITTO
// Selama MQTT_HOST masih "GANTI_IP_MOSQUITTO", MQTT otomatis NONAKTIF
// dan lampu tetap jalan normal dengan waktu hijau merata.
// =====================================================
const char* MQTT_HOST = "GANTI_IP_MOSQUITTO";
const int   MQTT_PORT = 1883;
const char* MQTT_USER = "";                     // kosongkan jika tanpa auth
const char* MQTT_PASS = "";
const char* MQTT_TOPIC = "lalin/kepadatan";     // payload: {"utara":12,"timur":5,"selatan":8,"barat":3}
const char* MQTT_TOPIC_STATUS = "lalin/status"; // dikirim ESP tiap ganti fase: {"a":0,"f":1,"d":10000}

bool mqttAktif() {
  return strlen(MQTT_HOST) > 0 && strcmp(MQTT_HOST, "GANTI_IP_MOSQUITTO") != 0;
}

WiFiClient espClient;
PubSubClient mqtt(espClient);

// =====================================================
// PIN & WAKTU
// =====================================================
// Urutan pin per arah: {Merah, Kuning, Hijau}
const int PIN[4][3] = {{1, 2, 3}, {4, 5, 6}, {7, 8, 9}, {10, 20, 21}};
const char* NAMA[4] = {"Utara", "Timur", "Selatan", "Barat"};

const unsigned long HIJAU_MIN = 5000;
const unsigned long HIJAU_MAX = 25000;
const unsigned long HIJAU_KOSONG = 2000;  // hijau untuk arah tanpa kendaraan
const unsigned long TOTAL_HIJAU = 40000;
const unsigned long WAKTU_KUNING = 2000;
const unsigned long WAKTU_SEMUA_MERAH = 1000;

// Data kepadatan
int kepadatan[4] = {10, 10, 10, 10};
unsigned long lastDataTime = 0;               // 0 = belum pernah dapat data
const unsigned long DATA_BASI = 10000;        // data > 10 dtk dianggap basi

// Koneksi
unsigned long lastReconnectTry = 0;
const unsigned long RECONNECT_INTERVAL = 10000;

// =====================================================
// ANTI-STUCK: state machine berbasis millis()
// Urutan fase tidak pernah menunggu WiFi/MQTT/data.
// =====================================================
const int F_MERAH = 0;
const int F_HIJAU = 1;
const int F_KUNING = 2;
int fase = F_MERAH;
int arahAktif = 0;
unsigned long faseMulai = 0;
unsigned long faseDurasi = WAKTU_SEMUA_MERAH;
unsigned long lastTerapkan = 0;

const unsigned long WDT_DETIK = 15;  // reset otomatis jika loop macet > 15 dtk

// -----------------------------------------------------
// Parser JSON sederhana, toleran terhadap spasi setelah titik dua
// (json.dumps Python menghasilkan {"utara": 12, ...})
int ambilNilaiJson(const String& json, const String& key) {
  int idx = json.indexOf("\"" + key + "\":");
  if (idx == -1) return -1;
  int start = idx + key.length() + 3;
  while (start < (int)json.length() && json[start] == ' ') start++;  // lewati spasi
  int end = start;
  while (end < (int)json.length() && (isDigit(json[end]) || json[end] == '-')) end++;
  if (end == start) return -1;
  return json.substring(start, end).toInt();
}

void simpanKepadatan(int u, int t, int s, int b, const char* sumber) {
  if (u < 0 || t < 0 || s < 0 || b < 0) return;
  kepadatan[0] = u;
  kepadatan[1] = t;
  kepadatan[2] = s;
  kepadatan[3] = b;
  lastDataTime = millis();
  Serial.printf("%s -> Utara:%d Timur:%d Selatan:%d Barat:%d\n", sumber, u, t, s, b);
}

// Callback MQTT
void onMessage(char* topic, byte* payload, unsigned int length) {
  String msg;
  for (unsigned int i = 0; i < length; i++) msg += (char)payload[i];
  int u = ambilNilaiJson(msg, "utara");
  int t = ambilNilaiJson(msg, "timur");
  int s = ambilNilaiJson(msg, "selatan");
  int b = ambilNilaiJson(msg, "barat");
  if (u < 0 || t < 0 || s < 0 || b < 0) {
    Serial.printf("MQTT payload tidak valid: %s\n", msg.c_str());
    return;
  }
  simpanKepadatan(u, t, s, b, "MQTT");
}

// Input manual via Serial: "K 10 5 8 3"
void bacaSerial() {
  if (!Serial.available()) return;
  String baris = Serial.readStringUntil('\n');
  baris.trim();
  int u, t, s, b;
  if (sscanf(baris.c_str(), "K %d %d %d %d", &u, &t, &s, &b) == 4) {
    simpanKepadatan(u, t, s, b, "Serial");
  }
}

// Koneksi di latar belakang. Tidak pernah dipanggil dari dalam loop menunggu.
void jagaKoneksi() {
  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - lastReconnectTry > RECONNECT_INTERVAL) {
      lastReconnectTry = millis();
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASS);  // non-blocking
    }
    return;
  }

  if (!mqttAktif()) return;  // placeholder belum diisi -> lewati MQTT

  if (!mqtt.connected()) {
    if (millis() - lastReconnectTry > RECONNECT_INTERVAL) {
      lastReconnectTry = millis();
      String id = "esp32-lalin-" + String((uint32_t)esp_random(), HEX);
      bool ok = (strlen(MQTT_USER) > 0)
                    ? mqtt.connect(id.c_str(), MQTT_USER, MQTT_PASS)
                    : mqtt.connect(id.c_str());
      if (ok) {
        mqtt.subscribe(MQTT_TOPIC);
        Serial.println("MQTT terhubung");
      } else {
        Serial.printf("MQTT gagal, rc=%d\n", mqtt.state());
      }
    }
    return;
  }
  mqtt.loop();
}

// Set satu arah ke warna tertentu, SEMUA arah lain dipaksa merah
// warna: 0 = merah, 1 = kuning, 2 = hijau
void setLampu(int arah, int warna) {
  for (int i = 0; i < 4; i++) {
    if (i == arah && warna != 0) {
      digitalWrite(PIN[i][0], LOW);
      digitalWrite(PIN[i][1], warna == 1 ? HIGH : LOW);
      digitalWrite(PIN[i][2], warna == 2 ? HIGH : LOW);
    } else {
      digitalWrite(PIN[i][0], HIGH);
      digitalWrite(PIN[i][1], LOW);
      digitalWrite(PIN[i][2], LOW);
    }
  }
}

// Hitung durasi hijau untuk satu arah.
// - Tanpa data / data basi / MQTT nonaktif -> bagi rata
// - Arah kosong (0 kendaraan)              -> HIJAU_KOSONG (singkat)
// - Arah lain                              -> HIJAU_MIN + bagian proporsional dari sisa waktu
unsigned long hitungWaktuHijau(int arah) {
  if (lastDataTime == 0 || millis() - lastDataTime > DATA_BASI) {
    return TOTAL_HIJAU / 4;
  }

  // Arah kosong -> hijau singkat
  if (kepadatan[arah] <= 0) return HIJAU_KOSONG;

  long total = 0;
  int aktif = 0;
  for (int i = 0; i < 4; i++) {
    if (kepadatan[i] > 0) {
      total += kepadatan[i];
      aktif++;
    }
  }
  int kosong = 4 - aktif;

  // Opsional: jika semua arah kosong, kembali ke bagi rata (hapus tanda // untuk mengaktifkan)
  // if (aktif == 0) return TOTAL_HIJAU / 4;

  // Sisa waktu setelah jatah minimum, dibagi proporsional hanya ke arah yang ada kendaraannya
  unsigned long sisa = TOTAL_HIJAU - kosong * HIJAU_KOSONG - aktif * HIJAU_MIN;
  unsigned long hijau = HIJAU_MIN + (sisa * (unsigned long)kepadatan[arah]) / total;
  if (hijau > HIJAU_MAX) hijau = HIJAU_MAX;
  if (hijau < HIJAU_MIN) hijau = HIJAU_MIN;
  return hijau;
}

// Terapkan keadaan lampu sesuai fase saat ini
void terapkanLampu() {
  switch (fase) {
    case F_MERAH:  setLampu(-1, 0);        break;
    case F_HIJAU:  setLampu(arahAktif, 2); break;
    case F_KUNING: setLampu(arahAktif, 1); break;
  }
}

// Kirim status fase untuk countdown di dashboard.
// Hanya 1 pesan kecil (~25 byte) per pergantian fase, bukan per detik. Dilewati jika MQTT putus.
void kirimStatus() {
  if (!mqttAktif() || !mqtt.connected()) return;
  char buf[48];
  snprintf(buf, sizeof(buf), "{\"a\":%d,\"f\":%d,\"d\":%lu}", arahAktif, fase, faseDurasi);
  mqtt.publish(MQTT_TOPIC_STATUS, buf);
}

void mulaiFase(int f, unsigned long durasi) {
  fase = f;
  faseDurasi = durasi;
  faseMulai = millis();
  terapkanLampu();
  kirimStatus();
}

// Maju ke fase berikutnya hanya berdasarkan waktu (millis), tidak bergantung jaringan
void updateFase() {
  if (millis() - faseMulai < faseDurasi) return;

  switch (fase) {
    case F_MERAH: {
      unsigned long hijau = hitungWaktuHijau(arahAktif);
      mulaiFase(F_HIJAU, hijau);
      Serial.printf("Hijau %s: %lu detik (kendaraan: %d)\n", NAMA[arahAktif],
                    hijau / 1000, kepadatan[arahAktif]);
      break;
    }
    case F_HIJAU:
      mulaiFase(F_KUNING, WAKTU_KUNING);
      Serial.printf("Kuning %s\n", NAMA[arahAktif]);
      break;
    case F_KUNING:
      arahAktif = (arahAktif + 1) % 4;
      mulaiFase(F_MERAH, WAKTU_SEMUA_MERAH);
      break;
  }
}

// Watchdog: reset otomatis jika loop() macet total
void aktifkanWatchdog() {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  esp_task_wdt_config_t cfg = {
      .timeout_ms = WDT_DETIK * 1000,
      .idle_core_mask = 0,
      .trigger_panic = true,
  };
  if (esp_task_wdt_init(&cfg) != ESP_OK) esp_task_wdt_reconfigure(&cfg);
#else
  esp_task_wdt_init(WDT_DETIK, true);
#endif
  esp_task_wdt_add(NULL);
}

// =====================================================
void setup() {
  Serial.begin(115200);

  for (int i = 0; i < 4; i++)
    for (int j = 0; j < 3; j++) pinMode(PIN[i][j], OUTPUT);

  setLampu(-1, 0);  // semua merah sejak awal (juga setelah reset watchdog)

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);  // tidak ditunggu, lampu langsung jalan

  if (mqttAktif()) {
    mqtt.setServer(MQTT_HOST, MQTT_PORT);
    mqtt.setCallback(onMessage);
    mqtt.setSocketTimeout(2);  // batasi blocking saat connect
    Serial.println("MQTT aktif");
  } else {
    Serial.println("MQTT NONAKTIF (placeholder). Waktu hijau dibagi rata.");
  }

  aktifkanWatchdog();

  arahAktif = 0;
  mulaiFase(F_MERAH, WAKTU_SEMUA_MERAH);
  Serial.println("Sistem Lampu Lalu Lintas Adaptif Siap.");
}

void loop() {
  esp_task_wdt_reset();

  updateFase();     // 1. urutan lampu (prioritas utama, murni waktu)
  jagaKoneksi();    // 2. jaringan di latar belakang
  bacaSerial();     // 3. input manual opsional

  // Tegaskan ulang output tiap 500 ms agar tidak ada lampu "nyangkut"
  if (millis() - lastTerapkan > 500) {
    lastTerapkan = millis();
    terapkanLampu();
  }

  delay(5);
}