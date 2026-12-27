import base64
import hmac
import io
import json
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error, request as urlrequest
from urllib.parse import parse_qs, urlencode, urlsplit

import qrcode
import qrcode.image.svg

# ==========================================
# KONFIGURASI OPENROUTER AI (AUTO-ROUTING)
# ==========================================

# Jangan tulis API key di kode. Set lewat environment variable OPENROUTER_API_KEY.
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

MODEL_CANDIDATES = [
    "openrouter/auto",
    "openrouter/free",
]

# Di hosting (mis. Render) variabel PORT terisi otomatis; di laptop tetap 127.0.0.1:5000
HOST = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
PORT = int(os.environ.get("PORT", "5000"))

# ==========================================
# ANTREAN, JADWAL, DAN ADMIN
# ==========================================
ADMIN_PIN = os.environ.get("ADMIN_PIN", "")  # set lewat environment variable, minimal 6 karakter
DB = "sapamedis_antrean.db"
WIB = timezone(timedelta(hours=7))
MENIT_PER_PASIEN = 10
MAKS_HARI_KE_DEPAN = 14
DURASI_KUNJUNGAN_MENIT = 30
NAMA_KLINIK = "Klinik SapaMedis"  # dipakai sebagai lokasi di Google Calendar

# CONTOH: ganti nama dokter dan jam sesuai klinik Anda. Hari: 0=Senin ... 6=Minggu
SENIN_SABTU = {0, 1, 2, 3, 4, 5}
JADWAL = {
    # nama poli: (kode, dokter, jam buka, jam tutup)
    "Poli Umum": ("PU", "dr. Faiza Kamila", "08:00", "14:00"),
    "Poli Penyakit Dalam": ("PD", "dr Chelsa Novarainy Simbolon. , Sp.PD", "14:00", "16:00"),
    "Poli Anak": ("AN", "dr. Amelia Andinni, Sp.A", "15:00", "17:00"),
    "Poli Kulit & Kelamin": ("KK", "dr. Octa Ria, Sp.DVE", "09:00", "11:00"),
    "Poli Mata": ("MT", "dr. Regina Ulianta, Sp.M", "08:00", "12:00"),
    "Poli THT": ("TH", "dr. Azizah Fetri Kania, Sp.THT", "09:00", "13:00"),
    "Poli Gigi": ("GG", "drg. Davina Ruth", "09:00", "14:00"),
    "Poli Saraf": ("SR", "dr. Ghina Sitepu, Sp.N", "10:00", "14:00"),
    "Poli Bedah": ("BD", "dr. Fara Zalila, Sp.B", "09:00", "13:00"),
    "IGD": ("IGD", "dr. Faiza Kamila Madjrul", "00:00", "23:59"),
}


def sekarang() -> datetime:
    return datetime.now(WIB)


def jam_pada(tanggal: date, jam: str) -> datetime:
    return datetime.combine(tanggal, datetime.strptime(jam, "%H:%M").time(), WIB)


def tentukan_tanggal(poli: str, diminta: str) -> tuple[date, str]:
    """Kembalikan (tanggal kunjungan, keterangan untuk pasien)."""
    kini = sekarang()
    if poli == "IGD":
        return kini.date(), "IGD buka 24 jam. Segera datang, tidak perlu menunggu antrean."
    _, _, buka, tutup = JADWAL[poli]
    try:
        pilihan = date.fromisoformat(diminta)
    except ValueError:
        pilihan = kini.date()
    batas = kini.date() + timedelta(days=MAKS_HARI_KE_DEPAN)
    tgl = min(max(pilihan, kini.date()), batas)
    while tgl.weekday() not in SENIN_SABTU or (tgl == kini.date() and kini >= jam_pada(tgl, tutup)):
        tgl += timedelta(days=1)
    pesan = f"Pendaftaran diterima. {poli} buka pukul {buka} - {tutup} WIB."
    if tgl != pilihan:
        pesan = (f"Pendaftaran diterima, tetapi poli tidak melayani pada tanggal pilihan. "
                 f"Jadwal dipindah ke {tgl:%d-%m-%Y}. {poli} buka pukul {buka} WIB.")
    elif tgl == kini.date() and kini < jam_pada(tgl, buka):
        pesan = f"Pendaftaran diterima. {poli} buka pukul {buka} WIB."
    return tgl, pesan


def buka_db() -> sqlite3.Connection:
    db = sqlite3.connect(DB, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS antrean (id INTEGER PRIMARY KEY, kode TEXT UNIQUE, nomor TEXT,"
        " tanggal TEXT, poli TEXT, nama TEXT, keluhan TEXT, router TEXT, checkin TEXT,"
        " status TEXT DEFAULT 'menunggu')"
    )
    return db


def daftar_antrean(poli: str, tanggal: date, nama: str, keluhan: str, router: str) -> tuple[str, str]:
    kode = f"SM-{uuid.uuid4().hex[:8].upper()}"
    with closing(buka_db()) as db:
        db.execute("BEGIN IMMEDIATE")  # cegah nomor ganda
        urut = db.execute("SELECT COUNT(*) FROM antrean WHERE tanggal=? AND poli=?",
                          (tanggal.isoformat(), poli)).fetchone()[0] + 1
        nomor = f"{JADWAL[poli][0]}-{urut:03d}"
        db.execute("INSERT INTO antrean (kode,nomor,tanggal,poli,nama,keluhan,router) VALUES (?,?,?,?,?,?,?)",
                   (kode, nomor, tanggal.isoformat(), poli, nama, keluhan, router))
        db.execute("COMMIT")
    return kode, nomor


def link_kalender(poli: str, dokter: str, nomor: str, mulai: datetime) -> str:
    """Tautan Google Calendar terisi otomatis (tanpa API key). Keluhan sengaja tidak dimasukkan."""
    selesai = mulai + timedelta(minutes=DURASI_KUNJUNGAN_MENIT)
    fmt = "%Y%m%dT%H%M%S"
    return "https://calendar.google.com/calendar/render?" + urlencode({
        "action": "TEMPLATE",
        "text": f"Ke dokter: {poli} ({nomor})",
        "dates": f"{mulai.strftime(fmt)}/{selesai.strftime(fmt)}",
        "ctz": "Asia/Jakarta",
        "details": f"Dokter: {dokter}\nNomor antrean: {nomor}\nJam adalah perkiraan, datang lebih awal.",
        "location": NAMA_KLINIK,
    })


def info_antrean(kode: str) -> dict | None:
    """Data antrean untuk pasien. Tidak memuat data pribadi maupun info teknis."""
    with closing(buka_db()) as db:
        r = db.execute("SELECT * FROM antrean WHERE kode=?", (kode,)).fetchone()
        if r is None:
            return None
        depan = db.execute(
            "SELECT COUNT(*) FROM antrean WHERE tanggal=? AND poli=? AND status='menunggu' AND id<?",
            (r["tanggal"], r["poli"], r["id"])).fetchone()[0]
    _, dokter, buka, tutup = JADWAL[r["poli"]]
    tgl = date.fromisoformat(r["tanggal"])
    # Jam yang dicatat di kalender
    jadwal_jam = max(sekarang(), jam_pada(tgl, buka)) + timedelta(minutes=depan * MENIT_PER_PASIEN)
    jadwal_jam = min(jadwal_jam, max(sekarang(), jam_pada(tgl, tutup) - timedelta(minutes=DURASI_KUNJUNGAN_MENIT)))
    if r["poli"] == "IGD":
        jadwal_jam = sekarang()
        estimasi, depan = "Segera", 0
    elif r["status"] == "dipanggil":
        estimasi, depan = "Sekarang giliran Anda", 0
    elif r["status"] == "selesai":
        estimasi, depan = "Sudah dilayani", 0
    else:
        mulai = max(sekarang(), jam_pada(tgl, buka))
        perkiraan = mulai + timedelta(minutes=depan * MENIT_PER_PASIEN)
        estimasi = f"sekitar {perkiraan:%H:%M} WIB"
        if perkiraan >= jam_pada(tgl, tutup):
            estimasi = "mendekati jam tutup, konfirmasi ke petugas"
    return {"nomor_antrean": r["nomor"], "poli": r["poli"], "dokter": dokter, "sisa_di_depan": depan,
            "estimasi": estimasi, "tanggal": tgl.strftime("%d-%m-%Y"),
            "tanggal_iso": tgl.isoformat(), "jam": f"{jadwal_jam:%H:%M}", "status": r["status"],
            "kalender_url": link_kalender(r["poli"], dokter, r["nomor"], jadwal_jam)}


def buat_qr(teks: str) -> str:
    keluaran = io.BytesIO()
    qrcode.make(teks, image_factory=qrcode.image.svg.SvgPathImage, box_size=20).save(keluaran)
    return "data:image/svg+xml;base64," + base64.b64encode(keluaran.getvalue()).decode()


def aksi_admin(data: dict) -> str:
    aksi = data.get("aksi")
    hari = sekarang().date().isoformat()
    with closing(buka_db()) as db:
        if aksi == "checkin":
            n = db.execute("UPDATE antrean SET checkin=? WHERE kode=? AND tanggal=?",
                           (f"{sekarang():%H:%M}", str(data.get("kode", "")).strip().upper(), hari)).rowcount
            return "Check-in berhasil." if n else "Kode tidak ditemukan untuk hari ini."
        if aksi == "panggil":
            poli = data.get("poli")
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE antrean SET status='selesai' WHERE tanggal=? AND poli=? AND status='dipanggil'",
                       (hari, poli))
            n = db.execute("UPDATE antrean SET status='dipanggil' WHERE id=(SELECT id FROM antrean WHERE"
                           " tanggal=? AND poli=? AND status='menunggu' ORDER BY id LIMIT 1)",
                           (hari, poli)).rowcount
            db.execute("COMMIT")
            return "Pasien berikutnya dipanggil." if n else "Tidak ada pasien menunggu."
    return ""


def data_admin() -> list[dict]:
    with closing(buka_db()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM antrean WHERE tanggal>=? ORDER BY tanggal, id",
                                            (sekarang().date().isoformat(),))]


ADMIN_PAGE = """<!DOCTYPE html>
<html lang="id"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin SapaMedis</title><script src="https://cdn.tailwindcss.com"></script></head>
<body class="bg-slate-100 p-4 text-slate-800"><div class="max-w-5xl mx-auto space-y-4">
<h1 class="text-2xl font-bold">Dashboard Admin</h1>
<div class="bg-white rounded-xl p-4 flex flex-wrap gap-2">
  <input id="pin" type="password" placeholder="PIN admin" class="border rounded-lg px-3 py-2">
  <button onclick="kirim({})" class="bg-sky-600 text-white rounded-lg px-4">Muat data</button>
  <input id="kode" placeholder="Scan / ketik kode booking" class="border rounded-lg px-3 py-2 flex-1">
  <button onclick="kirim({aksi:'checkin', kode: el('kode').value})" class="bg-teal-600 text-white rounded-lg px-4 py-2">Check-in</button>
</div>
<div class="bg-white rounded-xl p-4 flex flex-wrap gap-2">
  <select id="poli" class="border rounded-lg px-3 py-2">__OPSI__</select>
  <button onclick="kirim({aksi:'panggil', poli: el('poli').value})" class="bg-orange-500 text-white rounded-lg px-4 py-2">Panggil berikutnya</button>
  <span id="pesan" class="self-center text-sm"></span>
</div>
<div class="bg-white rounded-xl p-4 overflow-x-auto"><table class="w-full text-sm text-left"><thead><tr></tr></thead><tbody></tbody></table></div>
</div>
<script>
const el = id => document.getElementById(id);
const KOLOM = ['tanggal','nomor','kode','nama','poli','status','checkin','keluhan','router'];
KOLOM.forEach(k => { const th = document.createElement('th'); th.className = 'p-2'; th.textContent = k; document.querySelector('thead tr').appendChild(th); });
async function kirim(isi) {
  const res = await fetch('/api/admin', {method:'POST', headers:{'Content-Type':'application/json','X-PIN': el('pin').value}, body: JSON.stringify(isi)});
  const d = await res.json();
  el('pesan').textContent = d.error || d.pesan || '';
  if (!res.ok) return;
  const tbody = document.querySelector('tbody');
  tbody.replaceChildren(...d.data.map(r => { const tr = document.createElement('tr'); tr.className = 'border-t';
    KOLOM.forEach(k => { const td = document.createElement('td'); td.className = 'p-2'; td.textContent = r[k] ?? '-'; tr.appendChild(td); }); return tr; }));
}
</script></body></html>"""

HTML_PAGE = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SapaMedis - Pendaftaran & Triase AI</title>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
<style>
:root{--teal:#5bbcc6;--teal-d:#2f98a8;--blue:#86b4fb;--kuning:#fdc23e;--navy:#163257;--abu:#94a7bb;--muda:#f5f9fc}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Plus Jakarta Sans',system-ui,sans-serif;background:#e9f4f6;color:var(--navy);min-height:100vh;padding:24px}
button,input,select,textarea{font:inherit;color:inherit}
button{cursor:pointer;border:0;background:none}
.hidden{display:none!important}
.app{max-width:1240px;margin:0 auto;background:#fff;border-radius:40px;box-shadow:0 30px 70px rgba(47,152,168,.18);display:grid;grid-template-columns:110px minmax(0,1fr) 300px;overflow:hidden}
aside.menu{background:linear-gradient(180deg,var(--teal),#72c6cd);border-radius:0 48px 48px 0;color:#fff;display:flex;flex-direction:column;align-items:center;padding:28px 0;gap:14px}
.logo{font-weight:800;font-size:13px;text-align:center;margin-bottom:36px}
.logo i{display:block;font-size:26px;margin-bottom:6px}
.nav{width:58px;height:58px;border-radius:18px;color:#fff;font-size:19px;transition:.2s}
.nav span{display:block;font-size:9px;margin-top:4px;font-weight:600}
.nav:hover{background:rgba(255,255,255,.15);transform:translateY(-2px)}
.nav.aktif{background:rgba(255,255,255,.28)}
main{padding:28px;background:var(--muda);min-width:0}
header{display:flex;gap:16px;justify-content:space-between;align-items:center;flex-wrap:wrap;margin-bottom:22px}
h1{font-size:26px}.kecil{font-size:12px;color:var(--abu)}
.cari{flex:1;max-width:340px;position:relative}
.cari input{width:100%;padding:13px 44px 13px 18px;border:0;border-radius:14px;background:#fff;box-shadow:0 6px 18px rgba(22,50,87,.06)}
.cari i{position:absolute;right:16px;top:15px;color:var(--teal)}
.dua{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-bottom:18px}
.kartu{border-radius:22px;padding:22px;color:#fff;position:relative;overflow:hidden;min-height:150px}
.kartu p{font-size:12px;opacity:.9;margin-top:6px;max-width:62%}
.sambut{background:var(--teal-d)}.antre{background:var(--blue)}
.sambut svg{position:absolute;right:6px;bottom:0;width:120px}
.bulat{margin-top:16px;border:1.5px solid #fff;color:#fff;border-radius:12px;padding:7px 14px;font-weight:700;font-size:12px;position:relative}
.bulat:hover{background:#fff;color:var(--teal-d)}
.angka{font-size:36px;font-weight:800;margin-top:8px}
.tiga{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-bottom:18px}
.langkah{background:#fff;border-radius:18px;padding:14px;display:flex;gap:12px;align-items:center;text-align:left;box-shadow:0 8px 22px rgba(22,50,87,.06);transition:.2s;border:2px solid transparent}
.langkah:hover{transform:translateY(-3px)}
.langkah.aktif{border-color:var(--teal)}
.langkah:disabled{opacity:.5;cursor:not-allowed;transform:none}
.ikon{width:44px;height:44px;flex:none;border-radius:14px;display:grid;place-items:center;font-size:18px;background:#e3f4f5;color:var(--teal-d)}
.langkah b{display:block;font-size:14px}
.panel{background:#fff;border-radius:28px;padding:24px;box-shadow:0 10px 30px rgba(22,50,87,.06);animation:muncul .3s ease}
@keyframes muncul{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
h2{font-size:19px;margin-bottom:4px}
.form{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:16px}
.penuh{grid-column:1/-1}
label{font-size:12px;font-weight:700;display:block;margin-bottom:6px}
.form input,.form select,.form textarea{width:100%;border:1.5px solid #e3edf3;background:var(--muda);border-radius:14px;padding:11px 14px;outline:none}
.form input:focus,.form select:focus,.form textarea:focus{border-color:var(--teal);background:#fff}
.utama{background:var(--teal-d);color:#fff;border-radius:14px;padding:13px 20px;font-weight:700;width:100%;text-decoration:none;display:inline-block;text-align:center;font-size:14px;border:0}
.utama:hover{filter:brightness(1.08)}.utama:disabled{opacity:.6;cursor:wait}
.kal-atas{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;font-weight:800}
.kal-atas button{width:34px;height:34px;border-radius:10px;background:var(--muda)}
.kal{display:grid;grid-template-columns:repeat(7,1fr);gap:4px;text-align:center;font-size:13px}
.kal small{color:var(--abu);padding:4px 0}
.kal button{padding:9px 0;border-radius:11px;font-weight:600;position:relative}
.kal button:hover:not(:disabled){background:#e3f4f5}
.kal button:disabled{color:#c9d5df;cursor:default}
.kal button.hariini{box-shadow:inset 0 0 0 1.5px var(--teal)}
.kal button.pilih{background:var(--teal-d);color:#fff}
.kal button.janji::after{content:'';position:absolute;top:4px;right:20%;width:7px;height:7px;border-radius:50%;background:var(--kuning)}
.info{background:#fff7e3;color:#8a6100;border-radius:14px;padding:12px 14px;font-size:13px;font-weight:600;margin-top:14px}
aside.profil{padding:28px 22px;text-align:center}
.avatar{width:74px;height:74px;border-radius:50%;background:#e3eef8;margin:0 auto 10px;display:grid;place-items:center;font-size:24px;font-weight:800;color:var(--teal-d)}
.stat{display:grid;grid-template-columns:repeat(3,1fr);background:var(--muda);border-radius:16px;padding:12px;margin:16px 0}
.stat b{display:block;font-size:14px}
.blok{text-align:left;margin-top:18px}
.item{display:flex;gap:10px;align-items:center;background:var(--muda);border-radius:14px;padding:11px;margin-top:8px;font-size:12px}
.item .ikon{width:34px;height:34px;font-size:13px;background:#fff}
.gulir{max-height:300px;overflow:auto}
.tiket{background:linear-gradient(135deg,var(--teal-d),var(--teal));color:#fff;border-radius:22px;padding:22px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:14px;margin-top:14px}
.rinci{display:grid;grid-template-columns:1fr 170px;gap:16px;margin-top:16px;font-size:13px;line-height:2}
.rinci img{width:150px;height:150px}
.tombol{display:flex;gap:10px;flex-wrap:wrap;margin-top:16px}
.tombol>*{flex:1;min-width:170px}
.sekunder{background:#e3f4f5;color:var(--teal-d);border-radius:14px;padding:13px;font-weight:700;font-size:14px}
#image-preview{max-height:150px;border-radius:12px;margin-top:8px}
@media(max-width:1080px){.app{grid-template-columns:90px minmax(0,1fr)}aside.profil{grid-column:1/-1}}
@media(max-width:720px){body{padding:0}.app{display:block;border-radius:0}aside.menu{flex-direction:row;justify-content:space-around;border-radius:0 0 28px 28px;padding:12px;position:sticky;top:0;z-index:9}.logo{display:none}main{padding:16px}.dua,.tiga,.form,.rinci{grid-template-columns:1fr}}
@media print{body{background:#fff;padding:0}.app{display:block;box-shadow:none}aside,header,.dua,.tiga,.tombol{display:none!important}*{-webkit-print-color-adjust:exact;print-color-adjust:exact}}
</style>
</head>
<body>
<div class="app">
  <aside class="menu">
    <div class="logo"><i class="fa-solid fa-heart-pulse"></i>Sapa<br>Medis</div>
    <button class="nav aktif" data-v="beranda"><i class="fa-solid fa-house"></i><span>Beranda</span></button>
    <button class="nav" data-v="data"><i class="fa-solid fa-user-plus"></i><span>Daftar</span></button>
    <button class="nav" data-v="jadwal"><i class="fa-solid fa-user-doctor"></i><span>Dokter</span></button>
    <button class="nav" data-v="tiket"><i class="fa-solid fa-ticket"></i><span>Tiket</span></button>
  </aside>

  <main>
    <header>
      <div><h1 id="salam">Halo!</h1><div class="kecil" id="hari-ini"></div></div>
      <div class="cari"><input id="cari" placeholder="Cari poli atau dokter..." aria-label="Cari poli atau dokter"><i class="fa-solid fa-magnifying-glass"></i></div>
    </header>

    <div class="dua">
      <div class="kartu sambut">
        <h2>Selamat datang</h2>
        <p>Ada keluhan? Kami bantu pilihkan poli yang tepat.</p>
        <button class="bulat" data-v="data">+ Daftar berobat</button>
        <svg viewBox="0 0 120 130" aria-hidden="true">
          <circle cx="66" cy="78" r="52" fill="#fdc23e"/>
          <path d="M30 130c0-32 14-46 34-46s34 14 34 46z" fill="#fff"/>
          <circle cx="64" cy="56" r="22" fill="#f4c3a1"/>
          <path d="M40 58c-4-38 52-38 48 0-6-4-8-12-10-18-8 10-22 16-38 18z" fill="#163257"/>
          <path d="M50 90v14a14 14 0 0 0 28 0V90" fill="none" stroke="#2f98a8" stroke-width="3"/>
          <circle cx="78" cy="108" r="5" fill="#2f98a8"/>
        </svg>
      </div>
      <div class="kartu antre">
        <h2>Antrean Anda</h2>
        <div class="angka" id="ringkas-nomor">--</div>
        <p id="ringkas-info">Belum ada pendaftaran.</p>
      </div>
    </div>

    <div class="tiga">
      <button class="langkah" data-v="data"><span class="ikon"><i class="fa-solid fa-id-card"></i></span><span><b>1. Data Pasien</b><span class="kecil">Isi identitas</span></span></button>
      <button class="langkah" data-v="keluhan" id="l-keluhan" disabled><span class="ikon" style="background:#e8f0ff;color:#5b8ee6"><i class="fa-solid fa-stethoscope"></i></span><span><b>2. Keluhan</b><span class="kecil">Analisis AI</span></span></button>
      <button class="langkah" data-v="tiket" id="l-tiket" disabled><span class="ikon" style="background:#fff4da;color:#d89a12"><i class="fa-solid fa-ticket"></i></span><span><b>3. Tiket</b><span class="kecil">Antrean & kalender</span></span></button>
    </div>

    <section class="panel" id="v-beranda">
      <div class="kal-atas"><button data-geser="-1" aria-label="Bulan sebelumnya">&lsaquo;</button><span class="kal-judul"></span><button data-geser="1" aria-label="Bulan berikutnya">&rsaquo;</button></div>
      <div class="kal"></div>
      <p class="kecil" style="margin-top:12px">Klik tanggal (maksimal __MAKS__ hari ke depan) untuk mulai mendaftar.</p>
    </section>

    <section class="panel hidden" id="v-data">
      <h2>Data Pasien</h2><p class="kecil">Lengkapi identitas untuk memulai pemeriksaan awal.</p>
      <form id="form-pasien" class="form">
        <div class="penuh"><label for="nik">NIK</label><input id="nik" required maxlength="16" pattern="[0-9]{16}" inputmode="numeric" placeholder="16 digit NIK"></div>
        <div><label for="nama">Nama Lengkap</label><input id="nama" required placeholder="Contoh: Budi Santoso"></div>
        <div><label for="jenis_kelamin">Jenis Kelamin</label><select id="jenis_kelamin" required><option value="">-- Pilih --</option><option>Laki-laki</option><option>Perempuan</option></select></div>
        <div><label for="tgl_lahir">Tanggal Lahir</label><input type="date" id="tgl_lahir" required></div>
        <div><label for="umur">Umur (otomatis)</label><input type="number" id="umur" readonly></div>
        <div class="penuh"><label for="telepon">Nomor Telepon</label><input type="tel" id="telepon" required placeholder="081234567890"></div>
        <div class="penuh"><label for="alamat">Alamat Lengkap</label><textarea id="alamat" required rows="2" placeholder="Jalan, RT/RW, Kelurahan, Kecamatan, Kota"></textarea></div>
        <div class="penuh"><button class="utama">Lanjut ke Keluhan <i class="fa-solid fa-arrow-right"></i></button></div>
      </form>
    </section>

    <section class="panel hidden" id="v-keluhan">
      <h2>Keluhan & Tanggal Kunjungan</h2><p class="kecil">Ceritakan keluhan Anda. Foto boleh dilampirkan.</p>
      <form id="form-keluhan" class="form">
        <div class="penuh"><label for="keluhan">Keluhan</label><textarea id="keluhan" required rows="3" placeholder="Contoh: Demam sejak 2 hari, batuk, ruam di lengan..."></textarea></div>
        <div class="penuh"><label for="foto">Foto kondisi (opsional)</label><input type="file" id="foto" accept="image/*"><img id="image-preview" class="hidden" alt="Pratinjau foto"></div>
        <div class="penuh">
          <label>Tanggal Kunjungan</label>
          <div class="kal-atas"><button type="button" data-geser="-1" aria-label="Bulan sebelumnya">&lsaquo;</button><span class="kal-judul"></span><button type="button" data-geser="1" aria-label="Bulan berikutnya">&rsaquo;</button></div>
          <div class="kal"></div>
          <div class="info" id="info-tanggal"></div>
        </div>
        <div class="penuh"><button class="utama" id="btn-analisis"><i class="fa-solid fa-wand-magic-sparkles"></i> Analisis & Dapatkan Antrean</button></div>
      </form>
    </section>

    <section class="panel hidden" id="v-jadwal">
      <h2>Jadwal Dokter</h2><p class="kecil">Senin - Sabtu. IGD buka 24 jam setiap hari.</p>
      <div id="daftar-dokter"></div>
    </section>

    <section class="panel hidden" id="v-tiket">
      <h2>Pendaftaran Berhasil</h2>
      <div class="tiket">
        <div><div>Poli Tujuan</div><h2 id="res-poli"></h2><div id="res-nama"></div><div id="res-nik" style="font-size:12px"></div></div>
        <div style="text-align:right"><div>Nomor Antrean</div><div class="angka" id="res-antrean"></div><div id="res-kode" style="font-size:12px"></div></div>
      </div>
      <p class="info" id="res-jam"></p>
      <div class="rinci">
        <div>
          <div>Tanggal: <b id="res-tanggal"></b></div>
          <div>Dokter: <b id="res-dokter"></b></div>
          <div>Antrean di depan: <b id="res-sisa"></b></div>
          <div>Estimasi dipanggil: <b id="res-estimasi"></b></div>
          <div>Waktu daftar: <b id="res-waktu"></b></div>
        </div>
        <div style="text-align:center"><img id="res-qr" alt="QR check-in"><div class="kecil">Tunjukkan saat check-in</div></div>
      </div>
      <div class="item" style="display:block;line-height:1.7"><b>Analisis Awal Asisten AI</b><div id="res-diagnosis"></div><div class="kecil">Prediksi awal AI bukan diagnosis medis final.</div></div>
      <div class="tombol">
        <a class="utama kalender" target="_blank" rel="noopener"><i class="fa-solid fa-calendar-plus"></i> Simpan ke Google Calendar</a>
        <button class="sekunder" onclick="window.print()"><i class="fa-solid fa-print"></i> Cetak Tiket</button>
        <button class="sekunder" onclick="location.reload()">Daftar Pasien Baru</button>
      </div>
    </section>
  </main>

  <aside class="profil">
    <div class="avatar" id="avatar"><i class="fa-solid fa-user"></i></div>
    <b id="p-nama">Pasien Baru</b><div class="kecil" id="p-telp">Belum mengisi data</div>
    <div class="stat"><div><span class="kecil">Umur</span><b id="p-umur">-</b></div><div><span class="kecil">Gender</span><b id="p-gender">-</b></div><div><span class="kecil">Antrean</span><b id="p-antrean">-</b></div></div>
    <div class="blok"><b>Pengingat</b>
      <div id="p-kosong" class="item">Jadwal kunjungan akan muncul di sini.</div>
      <div id="p-janji" class="hidden">
        <div class="item"><span class="ikon"><i class="fa-regular fa-calendar"></i></span><div><b id="p-poli"></b><div class="kecil" id="p-waktu"></div></div></div>
        <a class="utama kalender" style="margin-top:8px" target="_blank" rel="noopener">+ Google Calendar</a>
      </div>
    </div>
    <div class="blok"><b>Buka hari ini</b><div id="buka-hari-ini" class="gulir"></div></div>
  </aside>
</div>

<script>
const JADWAL = __JADWAL__;
const MAKS = __MAKS__;
const $ = id => document.getElementById(id);
const semua = q => document.querySelectorAll(q);
const teks = (id, v) => { $(id).textContent = v; };
let pasien = null, tiket = null;

// Semua tanggal dihitung dalam WIB
const iso = d => d.toISOString().slice(0, 10);
const tglWIB = tambah => iso(new Date(Date.now() + (7 * 3600 + tambah * 86400) * 1000));
const HARI_INI = tglWIB(0), BATAS = tglWIB(MAKS);
const panjang = s => new Date(s + 'T00:00:00Z').toLocaleDateString('id-ID', {weekday:'long', day:'numeric', month:'long', year:'numeric', timeZone:'UTC'});
let dipilih = HARI_INI;
let bulan = new Date(HARI_INI.slice(0, 7) + '-01T00:00:00Z');

function gambarKalender() {
  semua('.kal-judul').forEach(e => e.textContent = bulan.toLocaleDateString('id-ID', {month:'long', year:'numeric', timeZone:'UTC'}));
  semua('.kal').forEach(kal => {
    kal.replaceChildren(...['Sen','Sel','Rab','Kam','Jum','Sab','Min'].map(h => Object.assign(document.createElement('small'), {textContent: h})));
    const awal = (bulan.getUTCDay() + 6) % 7;
    const jumlah = new Date(Date.UTC(bulan.getUTCFullYear(), bulan.getUTCMonth() + 1, 0)).getUTCDate();
    for (let i = 0; i < awal; i++) kal.appendChild(document.createElement('span'));
    for (let n = 1; n <= jumlah; n++) {
      const d = new Date(Date.UTC(bulan.getUTCFullYear(), bulan.getUTCMonth(), n)), s = iso(d);
      const b = Object.assign(document.createElement('button'), {type:'button', textContent:n});
      b.disabled = s < HARI_INI || s > BATAS || d.getUTCDay() === 0;
      if (s === HARI_INI) b.classList.add('hariini');
      if (s === dipilih) b.classList.add('pilih');
      if (tiket && s === tiket.tanggal_iso) b.classList.add('janji');
      b.onclick = () => { dipilih = s; gambarKalender(); if ($('v-keluhan').classList.contains('hidden')) buka(pasien ? 'keluhan' : 'data'); };
      kal.appendChild(b);
    }
  });
  teks('info-tanggal', 'Dipilih: ' + panjang(dipilih) + '. Jam kunjungan ditentukan sesuai poli, lalu bisa disimpan ke Google Calendar.');
}

function buka(v) {
  if (v === 'keluhan' && !pasien) v = 'data';
  if (v === 'tiket' && !tiket) v = 'data';
  if (v === 'data' && tiket) v = 'tiket';
  ['beranda','data','keluhan','jadwal','tiket'].forEach(x => $('v-' + x).classList.toggle('hidden', x !== v));
  semua('.nav, .langkah').forEach(b => b.classList.toggle('aktif', b.dataset.v === v));
}

function itemDokter(j) {
  const el = document.createElement('div'); el.className = 'item';
  el.innerHTML = '<span class="ikon"><i class="fa-solid fa-user-doctor"></i></span><div><b></b><div></div><div class="kecil"></div></div>';
  const [p, d, w] = el.querySelectorAll('b, div div');
  p.textContent = j.poli; d.textContent = j.dokter;
  w.textContent = j.poli === 'IGD' ? '24 jam' : j.buka + ' - ' + j.tutup + ' WIB';
  return el;
}
function gambarDokter(q = '') {
  const cocok = JADWAL.filter(j => (j.poli + ' ' + j.dokter).toLowerCase().includes(q.toLowerCase()));
  $('daftar-dokter').replaceChildren(...cocok.map(itemDokter));
  if (!cocok.length) teks('daftar-dokter', 'Tidak ditemukan.');
}

function tampilkanAntrean(d) {
  tiket = {...tiket, ...d};
  const isi = {antrean: d.nomor_antrean, tanggal: d.tanggal, dokter: d.dokter, sisa: d.sisa_di_depan + ' orang', estimasi: d.estimasi};
  for (const [k, v] of Object.entries(isi)) teks('res-' + k, v);
  teks('ringkas-nomor', d.nomor_antrean); teks('p-antrean', d.nomor_antrean);
  teks('ringkas-info', d.poli + ' - ' + d.estimasi);
  teks('p-poli', d.poli);
  teks('p-waktu', panjang(d.tanggal_iso) + ', sekitar ' + d.jam + ' WIB');
  semua('.kalender').forEach(a => { a.href = d.kalender_url; a.classList.toggle('hidden', d.status === 'selesai'); });
  $('p-janji').classList.remove('hidden'); $('p-kosong').classList.add('hidden');
}

semua('[data-v]').forEach(b => b.onclick = () => buka(b.dataset.v));
semua('[data-geser]').forEach(b => b.onclick = () => { bulan.setUTCMonth(bulan.getUTCMonth() + Number(b.dataset.geser)); gambarKalender(); });
$('cari').oninput = e => { gambarDokter(e.target.value); buka(e.target.value ? 'jadwal' : 'beranda'); };

$('tgl_lahir').max = HARI_INI;
$('tgl_lahir').onchange = e => {
  if (!e.target.value) return;
  const [y, m, d] = e.target.value.split('-').map(Number), [ty, tm, td] = HARI_INI.split('-').map(Number);
  $('umur').value = Math.max(0, ty - y - (tm < m || (tm === m && td < d) ? 1 : 0));
};

$('form-pasien').onsubmit = e => {
  e.preventDefault();
  pasien = {};
  ['nik','nama','tgl_lahir','umur','jenis_kelamin','telepon','alamat'].forEach(k => pasien[k] = $(k).value);
  teks('salam', 'Halo, ' + pasien.nama.split(' ')[0] + '!');
  teks('p-nama', pasien.nama); teks('p-telp', pasien.telepon);
  teks('p-umur', pasien.umur + ' th'); teks('p-gender', pasien.jenis_kelamin === 'Laki-laki' ? 'L' : 'P');
  teks('avatar', pasien.nama.trim().split(' ').filter(Boolean).slice(0, 2).map(x => x[0].toUpperCase()).join(''));
  $('l-keluhan').disabled = false;
  buka('keluhan');
};

$('foto').onchange = e => {
  const f = e.target.files[0], img = $('image-preview');
  img.classList.toggle('hidden', !f);
  if (f) img.src = URL.createObjectURL(f);
};

$('form-keluhan').onsubmit = async e => {
  e.preventDefault();
  const btn = $('btn-analisis'), semula = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> AI sedang menganalisis (maks. ~40 detik)...';
  const form = new FormData();
  form.append('pasien', JSON.stringify(pasien));
  form.append('keluhan', $('keluhan').value);
  form.append('tanggal', dipilih);
  if ($('foto').files[0]) form.append('foto', $('foto').files[0]);
  const stop = new AbortController(), timer = setTimeout(() => stop.abort(), 50000);
  try {
    const res = await fetch('/api/diagnosa', {method:'POST', body:form, signal:stop.signal});
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || 'HTTP ' + res.status);
    teks('res-poli', data.poli); teks('res-nama', pasien.nama); teks('res-nik', 'NIK ' + pasien.nik);
    teks('res-kode', data.kode_unik); teks('res-waktu', data.waktu);
    teks('res-diagnosis', data.analisis_ai || ''); teks('res-jam', data.keterangan);
    $('res-qr').src = data.qr;
    tampilkanAntrean(data);
    dipilih = data.tanggal_iso;
    bulan = new Date(dipilih.slice(0, 7) + '-01T00:00:00Z');
    gambarKalender();
    $('l-tiket').disabled = false; $('l-keluhan').disabled = true;
    buka('tiket');
    setInterval(async () => {
      const r = await fetch('/api/status?kode=' + encodeURIComponent(data.kode_unik));
      if (r.ok) tampilkanAntrean(await r.json());
    }, 10000);
  } catch (err) {
    alert(err.name === 'AbortError' ? 'Waktu tunggu habis. Cek koneksi internet atau coba tanpa foto.' : 'Gagal: ' + err.message);
  } finally {
    clearTimeout(timer); btn.disabled = false; btn.innerHTML = semula;
  }
};

teks('hari-ini', panjang(HARI_INI));
const libur = new Date(HARI_INI + 'T00:00:00Z').getUTCDay() === 0;
$('buka-hari-ini').replaceChildren(...JADWAL.filter(j => !libur || j.poli === 'IGD').map(itemDokter));
gambarDokter();
gambarKalender();
buka('beranda');
</script>
</body>
</html>
"""


def parse_multipart(content_type: str, body: bytes):
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = BytesParser(policy=default).parsebytes(header + body)
    fields = {}
    file_data = None

    for part in msg.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            file_data = {
                "filename": filename,
                "content_type": part.get_content_type() or "image/jpeg",
                "bytes": payload,
            }
        elif name:
            charset = part.get_content_charset() or "utf-8"
            fields[name] = payload.decode(charset, errors="replace")

    return fields, file_data


def _extract_json_object(raw_text: str) -> dict:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        return {
            "poli": "Poli Umum",
            "kode_poli": "PU",
            "analisis": cleaned or "Silakan menuju poli tujuan untuk pemeriksaan.",
        }


def call_openrouter(pasien: dict, keluhan: str, file_data: dict | None) -> tuple[dict, str]:
    system_prompt = (
        "Anda adalah asisten AI triase medis rumah sakit bernama SapaMedis. "
        "Analisis keluhan pasien (dan foto jika ada), beri diagnosis awal singkat, "
        "dan pilih SATU poli: Poli Umum, Poli Penyakit Dalam, Poli Anak, Poli Kulit & Kelamin, "
        "Poli Mata, Poli THT, Poli Gigi, Poli Saraf, Poli Bedah, atau IGD.\n"
        "Balas HANYA JSON valid tanpa markdown:\n"
        '{"poli": "Nama Poli", "kode_poli": "PU", "analisis": "Penjelasan singkat."}'
    )

    has_image = bool(file_data and file_data["bytes"])
    user_content = (
        f"Pasien: Umur {pasien.get('umur')} thn, "
        f"{pasien.get('jenis_kelamin')}.\nKeluhan: {keluhan}"
    )

    if has_image:
        b64 = base64.b64encode(file_data["bytes"]).decode("utf-8")
        content_payload = [
            {"type": "text", "text": user_content},
            {
                "type": "image_url",
                "image_url": {"url": f"data:{file_data['content_type']};base64,{b64}"},
            },
        ]
    else:
        content_payload = user_content

    errors = []
    for candidate in MODEL_CANDIDATES:
        payload = json.dumps(
            {
                "model": candidate,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content_payload},
                ],
                "temperature": 0.3,
            }
        ).encode("utf-8")

        req = urlrequest.Request(
            OPENROUTER_URL,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
                "HTTP-Referer": f"http://{HOST}:{PORT}",
                "X-Title": "SapaMedis",
            },
        )

        try:
            print(f"[OpenRouter] Mencoba route: {candidate}")
            with urlrequest.urlopen(req, timeout=18) as resp:
                res_json = json.loads(resp.read().decode("utf-8"))
            if "error" in res_json:
                raise RuntimeError(res_json["error"].get("message", "Error OpenRouter"))
            ai_text = res_json["choices"][0]["message"]["content"]
            used_model = res_json.get("model") or candidate
            return _extract_json_object(ai_text), used_model
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            msg = f"{candidate} -> HTTP {exc.code}: {detail[:200]}"
            print(f"[OpenRouter] {msg}")
            errors.append(msg)
        except Exception as exc:
            msg = f"{candidate} -> {exc}"
            print(f"[OpenRouter] {msg}")
            errors.append(msg)

    raise RuntimeError("Semua route OpenRouter gagal: " + " | ".join(errors))


class SapaMedisHandler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/api/status":
            info = info_antrean(parse_qs(url.query).get("kode", [""])[0])
            self._send_json(200 if info else 404, info or {"error": "Kode tidak ditemukan"})
        elif url.path in ("/", "/index.html", "/admin"):
            opsi = "".join(f"<option>{p.replace('&', '&amp;')}</option>" for p in JADWAL if p != "IGD")
            jadwal = [{"poli": p, "dokter": d, "buka": b, "tutup": t} for p, (_, d, b, t) in JADWAL.items()]
            halaman = (ADMIN_PAGE.replace("__OPSI__", opsi) if url.path == "/admin"
                       else HTML_PAGE.replace("__JADWAL__", json.dumps(jadwal))
                       .replace("__MAKS__", str(MAKS_HARI_KE_DEPAN)))
            body = halaman.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404, "Not Found")

    def _admin(self):
        if len(ADMIN_PIN) < 6:
            return self._send_json(403, {"error": "Isi ADMIN_PIN (minimal 6 karakter) di file SapaMedis.py"})
        if not hmac.compare_digest(self.headers.get("X-PIN", "").encode(), ADMIN_PIN.encode()):
            return self._send_json(401, {"error": "PIN salah"})
        try:
            isi = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            pesan = aksi_admin(isi)
            self._send_json(200, {"pesan": pesan, "data": data_admin()})
        except Exception as exc:
            print(f"[Error /api/admin] {exc}")
            self._send_json(500, {"error": "Gagal memproses, lihat Terminal."})

    def do_POST(self):
        if self.path == "/api/admin":
            return self._admin()
        if self.path != "/api/diagnosa":
            self.send_error(404, "Not Found")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            content_type = self.headers.get("Content-Type", "")

            fields, file_data = parse_multipart(content_type, body)
            pasien = json.loads(fields.get("pasien", "{}"))
            keluhan = fields.get("keluhan", "")

            parsed_ai, router_used = call_openrouter(pasien, keluhan, file_data)
            poli = parsed_ai.get("poli", "Poli Umum")
            if poli not in JADWAL:
                poli = "Poli Umum"
            analisis = parsed_ai.get("analisis", "Silakan menuju poli tujuan.")

            tanggal, keterangan = tentukan_tanggal(poli, fields.get("tanggal", ""))
            kode_unik, _ = daftar_antrean(poli, tanggal, str(pasien.get("nama", "")), keluhan, router_used)
            print(f"[AI] {kode_unik} memakai model: {router_used}")

            self._send_json(
                200,
                {
                    **info_antrean(kode_unik),
                    "kode_unik": kode_unik,
                    "analisis_ai": analisis,
                    "keterangan": keterangan,
                    "qr": buat_qr(kode_unik),
                    "waktu": sekarang().strftime("%d %b %Y, %H:%M WIB"),
                },
            )
        except Exception as exc:
            print(f"[Error /api/diagnosa] {exc}")
            self._send_json(500, {"error": "Analisis gagal. Silakan hubungi petugas pendaftaran."})

    def log_message(self, fmt, *args):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] " + fmt % args)


if __name__ == "__main__":
    if not OPENROUTER_API_KEY:
        print("PERINGATAN: OPENROUTER_API_KEY masih kosong, analisis AI akan gagal.")
    server = ThreadingHTTPServer((HOST, PORT), SapaMedisHandler)
    print(f"SapaMedis berjalan di http://{HOST}:{PORT}  (Ctrl+C untuk berhenti)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()