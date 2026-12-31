# Lampu Lalu Lintas Adaptif

Sistem lampu lalu lintas yang durasi hijaunya menyesuaikan kepadatan kendaraan. Kamera (atau gambar) dianalisis lewat **Roboflow**, kendaraan dihitung per arah di dalam zona (ROI), lalu jumlahnya dikirim lewat **MQTT** ke **ESP32** yang mengatur lampu. Status lampu dikirim balik ke dashboard untuk menampilkan countdown.

![Tampilan dashboard saat berjalan](docs/dashboard.png)

## Daftar isi

1. [Cara kerja](#cara-kerja)
2. [Fitur](#fitur)
3. [Struktur folder](#struktur-folder)
4. [Kebutuhan](#kebutuhan)
5. [Instalasi dan konfigurasi](#instalasi-dan-konfigurasi)
6. [Menjalankan sistem](#menjalankan-sistem)
7. [Setup ESP32](#setup-esp32)
8. [Protokol MQTT](#protokol-mqtt)

## Cara kerja

```
Kamera / gambar
      │
      ▼
Dashboard Flask (app.py) ──► Roboflow Workflow
      │                            │
      │ ◄── kotak deteksi ─────────┘
      ▼
Hitung kendaraan per zona (utara, timur, selatan, barat)
      │
      ▼  lalin/kepadatan
Broker Mosquitto ──────────► ESP32 ──► 4 set lampu (merah, kuning, hijau)
      ▲                         │
      └───── lalin/status ◄─────┘   (fase dan durasi, untuk countdown di dashboard)
```

1. Dashboard mengambil frame dari kamera dan mengirimnya ke Roboflow.
2. Kotak deteksi dikelompokkan ke empat zona. Urutan zona sama dengan urutan arah di ESP32: utara, timur, selatan, barat.
3. Setiap beberapa detik (`MQTT_INTERVAL`), jumlah kendaraan per arah dipublikasikan ke topik `lalin/kepadatan`.
4. ESP32 menerima data itu dan menghitung durasi hijau tiap arah. Urutan lampu tetap berjalan berdasarkan waktu, jadi tidak macet saat WiFi atau MQTT putus.
5. Setiap pergantian fase, ESP32 mengirim statusnya ke `lalin/status`. Dashboard memakainya untuk menampilkan sisa waktu tiap lampu.

## Fitur

- Deteksi kendaraan dari gambar atau kamera langsung, dengan batas confidence yang bisa diatur.
- Zona ROI yang bisa digambar ulang dari halaman dashboard dan tersimpan di `zones.json`.
- Hitung kendaraan per zona, dengan opsi menyembunyikan objek di luar zona.
- Panel lampu lalu lintas dengan countdown yang mengikuti status ESP32.
- Fallback otomatis: tanpa data baru, ESP32 membagi waktu hijau rata.
- ESP32 memakai state machine berbasis `millis()` dan watchdog, sehingga lampu tidak menggantung.
- Input manual lewat Serial Monitor untuk pengujian tanpa kamera.

## Struktur folder

```
lampu-lalin-adaptif/
├── README.md
├── .gitignore
├── dashboard/                      # aplikasi web (Flask)
│   ├── app.py                      # server: deteksi, hitung zona, MQTT, API
│   ├── templates/
│   │   └── index.html              # halaman dashboard
│   ├── requirements.txt            # dependensi Python
│   ├── run.bat                     # menjalankan dashboard di Windows
│   ├── .env.example                # contoh konfigurasi; salin menjadi .env
│   └── zones.json                  # dibuat otomatis saat zona diubah (tidak di-commit)
├── esp32/
│   └── lampu_lalin_mqtt/           # nama folder harus sama dengan nama .ino
│       ├── lampu_lalin_mqtt.ino    # program ESP32
│       ├── secrets.h.example       # contoh WiFi dan IP broker; salin menjadi secrets.h
│       └── secrets.h               # data pribadi Anda (tidak di-commit)
└── docs/                           # foto/screenshot untuk README
```

`.env` dan `secrets.h` berisi kunci API, password WiFi, dan IP lokal, jadi keduanya masuk `.gitignore` dan tidak ikut terunggah ke repo.

## Kebutuhan

- Python 3.9 atau lebih baru
- Broker MQTT [Mosquitto](https://mosquitto.org/download/)
- Akun Roboflow dengan satu Workflow yang mendeteksi kendaraan
- ESP32, 4 set LED merah/kuning/hijau, dan resistor
- Arduino IDE dengan library **PubSubClient**
- Laptop/PC dan ESP32 berada di jaringan WiFi yang sama

## Instalasi dan konfigurasi

### 1. Dependensi Python

Di Windows, cukup klik dua kali `dashboard\run.bat`. Pertama kali dijalankan, skrip ini membuat `.env` dari `.env.example` (isi dulu, lalu jalankan lagi), membuat virtual environment, dan memasang paket. Cara manual:

```
cd dashboard
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

### 2. File `.env`

Salin `dashboard/.env.example` menjadi `dashboard/.env` (dilakukan otomatis oleh `run.bat`), lalu isi:

| Variabel | Fungsi | Contoh |
|---|---|---|
| `ROBOFLOW_API_KEY` | Kunci API Roboflow | (isi sendiri) |
| `ROBOFLOW_WORKSPACE` | Nama workspace | (isi sendiri) |
| `ROBOFLOW_WORKFLOW_ID` | ID workflow | (isi sendiri) |
| `ROBOFLOW_API_URL` | Alamat API Roboflow | `https://serverless.roboflow.com` |
| `MQTT_HOST` | Alamat broker. Kosongkan untuk menonaktifkan MQTT | `127.0.0.1` |
| `MQTT_PORT` | Port broker | `1883` |
| `MQTT_USER`, `MQTT_PASS` | Kredensial broker (kosong jika tanpa autentikasi) | |
| `MQTT_TOPIC` | Topik data kepadatan | `lalin/kepadatan` |
| `MQTT_STATUS_TOPIC` | Topik status dari ESP32 | `lalin/status` |
| `MQTT_INTERVAL` | Jeda publish dalam detik. Harus kurang dari 10 | `3` |
| `MQTT_MAX_AGE` | Publish berhenti jika tidak ada deteksi baru selama ini (detik) | `30` |

Dashboard berjalan di laptop yang sama dengan broker, jadi `MQTT_HOST=127.0.0.1` sudah benar dan tidak terpengaruh IP jaringan yang berubah-ubah.

### 3. Mosquitto (Windows)

Mosquitto 2.x secara bawaan hanya menerima koneksi dari komputer yang sama. Agar ESP32 bisa tersambung, isi `C:\Program Files\Mosquitto\mosquitto.conf` dengan:

```
listener 1883 0.0.0.0
allow_anonymous true
```

Lalu, di Command Prompt sebagai Administrator:

```
net stop mosquitto
net start mosquitto
sc config mosquitto start= auto
```

Buka port di firewall (PowerShell sebagai Administrator) dan pastikan jaringan WiFi berstatus **Private**:

```
New-NetFirewallRule -DisplayName "Mosquitto 1883" -Direction Inbound -Protocol TCP -LocalPort 1883 -Action Allow
```

Cek bahwa hanya satu broker yang mendengarkan:

```
netstat -ano | findstr 1883
```

Hasilnya harus satu baris `0.0.0.0:1883 ... LISTENING`.

## Menjalankan sistem

Urutan menyalakan:

1. **Broker.** Pastikan service Mosquitto berjalan (langkah di atas).
2. **Cek IP laptop** dengan `ipconfig`. Jika berbeda dari `MQTT_HOST` di `secrets.h`, perbarui dan unggah ulang ke ESP32.
3. **Dashboard.** Jalankan `dashboard\run.bat` (atau `python app.py` dari folder `dashboard`), lalu buka <http://127.0.0.1:5000>.
4. **ESP32.** Nyalakan. Serial Monitor harus menampilkan `MQTT terhubung`.

Cara memakai dashboard:

| Bagian | Fungsi |
|---|---|
| **Choose image** | Unggah gambar untuk mencoba deteksi. Gambar diam **tidak** dikirim ke MQTT. |
| **Turn on camera** | Deteksi terus-menerus dari kamera. Hanya frame kamera yang dikirim ke MQTT. |
| **Minimum confidence** | Batas keyakinan deteksi. Naikkan jika banyak salah deteksi. |
| **Hide objects outside zones** | Sembunyikan objek yang tidak masuk zona mana pun. |
| **Edit zones / Redraw / Reset** | Gambar ulang zona ROI. Perubahan tersimpan di `zones.json`. Reset mengembalikan zona bawaan. |
| **Traffic lights** | Warna dan sisa waktu tiap arah, berdasarkan status dari ESP32. |
| **Detections** | Daftar objek yang terdeteksi, atau jumlah per zona. |

Zona bawaan: **Red → North**, **Yellow → East**, **Blue → South**, **Green → West**.

![Zona ROI pada tampilan kamera](docs/dashboard-zones.png)

## Setup ESP32

### Pengkabelan

Setiap arah memakai tiga pin keluaran (HIGH = lampu menyala). Pasang resistor (misalnya 220 Ω) seri dengan tiap LED.

| Arah | Merah | Kuning | Hijau |
|---|---|---|---|
| Utara | 1 | 2 | 3 |
| Timur | 4 | 5 | 6 |
| Selatan | 7 | 8 | 9 |
| Barat | 10 | 20 | 21 |

Pin bisa diubah lewat array `PIN` di file `.ino`.

### Konfigurasi

Di folder `esp32/lampu_lalin_mqtt/`, salin `secrets.h.example` menjadi `secrets.h`, lalu isi:

```cpp
const char* WIFI_SSID = "nama-wifi";
const char* WIFI_PASS = "password-wifi";
const char* MQTT_HOST = "192.168.x.x";   // IP laptop (hasil ipconfig), tanpa spasi
```

Buka `lampu_lalin_mqtt.ino` di Arduino IDE (file `secrets.h` ikut terbuka sebagai tab). Pasang library **PubSubClient** lewat Library Manager, pilih board ESP32 yang dipakai, lalu unggah.

### Serial Monitor (115200 baud)

Keluaran yang normal:

```
MQTT aktif
Sistem Lampu Lalu Lintas Adaptif Siap.
MQTT terhubung
MQTT -> Utara:12 Timur:5 Selatan:8 Barat:3
Hijau Utara: 20 detik (kendaraan: 12)
Kuning Utara
```

Jika koneksi gagal, ESP32 menulis `MQTT gagal, rc=...`. Nilai `-2` biasanya berarti IP salah atau firewall memblokir, dan `5` berarti broker menolak autentikasi.

Untuk menguji tanpa kamera, ketik di Serial Monitor `K 10 5 8 3` (utara, timur, selatan, barat).

## Protokol MQTT

| Topik | Arah | Dikirim | Isi |
|---|---|---|---|
| `lalin/kepadatan` | Dashboard → ESP32 | Tiap `MQTT_INTERVAL` detik selama kamera aktif dan ada deteksi baru | Jumlah kendaraan per arah |
| `lalin/status` | ESP32 → Dashboard | Tiap pergantian fase | Arah aktif, fase, dan durasi |

**`lalin/kepadatan`**

```json
{"utara":12,"timur":5,"selatan":8,"barat":3}
```

Nama arah (`utara`, `timur`, `selatan`, `barat`) adalah bagian dari protokol dan tidak diterjemahkan.

**`lalin/status`**

```json
{"a":0,"f":1,"d":10000}
```

| Kunci | Arti |
|---|---|
| `a` | Arah aktif: 0 utara, 1 timur, 2 selatan, 3 barat |
| `f` | Fase: 0 semua merah, 1 hijau, 2 kuning |
| `d` | Durasi fase dalam milidetik |

ESP32 menganggap data kepadatan **basi** setelah 10 detik. Karena itu `MQTT_INTERVAL` harus kurang dari 10 detik. Jika tidak ada deteksi baru selama `MQTT_MAX_AGE` detik, dashboard berhenti mengirim dan ESP32 kembali membagi waktu hijau rata.

Untuk memantau lalu lintas pesan:

```
mosquitto_sub -h localhost -t "lalin/#" -v
```
"# Smartflow" 
"# Smartflow"  git init git add . git commit -m "first commit" git branch -M main git remote add origin https://github.com/RkmPs/Smartflow.git git push -u origin main
"# Smartflow"  git init git add . git commit -m "first commit" git branch -M main git remote add origin https://github.com/RkmPs/Smartflow.git git push -u origin main
"# Smartflow" 
