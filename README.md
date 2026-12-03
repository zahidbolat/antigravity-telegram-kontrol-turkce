# Antigravity IDE - Telegram Köprüsü

Bilgisayar başında değilken Antigravity IDE içindeki ajan sohbetini Telegram'dan yönetmek için yazdığım küçük bir köprü. Telefondan mesaj atıyorsun, köprü mesajı açık olan IDE penceresindeki sohbet kutusuna yazıp cevabı bekliyor ve bitince sana geri yolluyor.

Yanıt uzunsa 4000 karakterlik parçalara bölüp atıyor, işlem uzarsa da sohbeti şişirmeden 15 saniyede bir tek durum mesajını güncelliyor. IDE dosya değişikliği ya da komut çalıştırma izni istediğinde haber veriyor; `/onayla` ya da `/reddet` yazarak onaylayabiliyorsun.

## Nasıl çalışıyor, neler yapılabiliyor?

Köprüyü ayağa kaldırdığında Telegram'a hazır olduğuna dair bir mesaj düşüyor.

![Köprü başlangıç bildirimi](gorseller/01-baslangic.jpg)

Komutların hepsini ezberlemene gerek yok; sol alttaki **Menü** butonuna basınca açıklamalarıyla birlikte liste çıkıyor.

![Telegram komut menüsü](gorseller/02-menu-kisayollar.jpg)

### Bağlantıyı ve açık projeyi kontrol etme (`/durum`)

`/durum` yazdığında köprü o an hangi Antigravity penceresine bağlı olduğunu ve sohbet panelinin hazır olup olmadığını söylüyor.

![Durum komutu çıktısı](gorseller/03-durum.jpg)

### Model ve düşünme seviyesi değiştirme (`/model`)

`/model` komutu IDE'deki mevcut modelleri ve `Low / Medium / High / Extra High` seviyelerini numaralı olarak listeliyor. Sadece numarasını yazarak (`/model 9` gibi) geçiş yapabiliyorsun.

![Model listesi](gorseller/04-model-listesi.jpg)

![Model değiştirme örneği](gorseller/05-model-gecisi.jpg)

### Anlık ekran görüntüsü alma (`/ekran`)

Ajan ne yapıyor, editörde hangi dosya açık görmek istersen `/ekran` yazman yeterli; pencerenin o anki görüntüsünü fotoğraf olarak gönderiyor.

![Ekran görüntüsü komutu](gorseller/06-ekran.jpg)

### Mesaj gönderme, yanıt alma ve onaylar

Normal bir mesaj yazdığında doğrudan IDE sohbetine iletiliyor. Ajan çalışırken bekleme mesajı ara ara güncelleniyor, iş bitince IDE'deki yanıt olduğu gibi Telegram'a geliyor.

![Mesaj gönderme ve çalışma durumu](gorseller/07-mesaj-gonderme.jpg)

Ajan bir dosya düzenlemesi veya terminal komutu için onay bekliyorsa Telegram'dan bildirim alıyorsun.

![IDE yanıtı ve onay bildirimi](gorseller/08-yanit-ve-onay.jpg)

Bekleyen izni `/onayla` ile kabul edebilir, `/reddet` ile geri çevirebilir ya da o an devam eden uzun bir işlemi `/iptal` yazarak durdurabilirsin.

![Onayla komutu](gorseller/09-onayla.jpg)

![İptal komutu](gorseller/10-iptal.jpg)

---

## Kurulum ve çalıştırma

Ekstra port ayarı veya kısayol düzenlemesiyle uğraşmana gerek yok.

### Gereksinimler

- Python 3.10 veya üzeri (kurulumda *Add Python to PATH* işaretli olsun)
- Antigravity IDE
- Bir Telegram bot token'ı ve kendi Telegram kullanıcı ID'n
  - Bot token için Telegram'da `@BotFather` üzerinden `/newbot` yazman yeterli.
  - Kendi sayısal kullanıcı ID'ni öğrenmek için `@userinfobot`'a mesaj atabilirsin. Bot başkalarına cevap vermesin diye sadece senin ID'ni kabul ediyor.

### Tek adımda başlatma (Windows)

Repoyu indirip `baslat.bat` dosyasına çift tıklaman (veya terminalden çalıştırman) yeterli:

```powershell
git clone https://github.com/zahidbolat/antigravity-telegram-kontrol-turkce.git
cd antigravity-telegram-kontrol-turkce
.\baslat.bat
```

`baslat.bat` ilk çalıştırmada kalan her şeyi kendisi halleder:

1. `playwright` ve `python-telegram-bot` kurulu değilse `requirements.txt` üzerinden otomatik kurar (ekstra tarayıcı indirmez, mevcut Antigravity penceresine bağlanır).
2. `.env` dosyası yoksa terminalde bot token'ını ve Telegram kullanıcı ID'ni sorup `.env` dosyasını kendisi oluşturur. Bu dosya `.gitignore` içinde olduğu için sadece senin bilgisayarında kalır.
3. Antigravity IDE kapalıysa uzaktan kontrol portu (`9222`) açık şekilde kendisi başlatır. IDE o an normal modda (port kapalı) açıksa dosyalarını kaybetmemen için sorar; onay verirsen kapatıp doğru portla yeniden açar.

Köprüyü kapatmak için `kapat.bat` çalıştırabilir veya terminalde `Ctrl + C` yapabilirsin. IDE'den ayrı bir pencerede çalıştığı için IDE içinde başka bir projeye geçsen bile bağlantı kopmaz.

### Manuel kurulum (isteğe bağlı)

İstersen adımları kendin de yapabilirsin:

```powershell
python -m pip install -r requirements.txt
copy .env.example .env
```

`.env` içine bilgilerini yazdıktan sonra `python bridge.py` ile başlatabilirsin:

```env
TELEGRAM_BOT_TOKEN=123456789:ABCdef...
ALLOWED_USER_ID=987654321
ANTIGRAVITY_CDP_URL=http://127.0.0.1:9222
```

Antigravity'yi farklı bir klasöre kurduysan ve otomatik bulunamazsa `.env` içine `ANTIGRAVITY_EXE=...` satırıyla tam yolunu ekleyebilirsin. IDE'yi elle açmak istersen de şu parametreyle başlatman yeterli:

```powershell
& "$env:LOCALAPPDATA\Programs\Antigravity IDE\Antigravity IDE.exe" --remote-debugging-port=9222
```

*(Bazı kurulumlarda yol `%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe` şeklinde olabiliyor.)*

---

## PowerShell kısayolları (isteğe bağlı)

Her seferinde klasöre girmeden herhangi bir dizinden `ag`, `agstop`, `agdir` yazabilmek için PowerShell profiline (`notepad $PROFILE`) şunları ekleyebilirsin:

```powershell
$script:AgBridgeDir = "C:\KLASOR_YOLU\antigravity-telegram-kontrol-turkce"

function agstop {
    Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" |
        Where-Object { $_.CommandLine -like "*bridge.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function agdir { Set-Location $script:AgBridgeDir }

function ag {
    agstop
    Set-Location $script:AgBridgeDir
    $env:AG_BRIDGE_LOOP = "1"
    try {
        while ($true) {
            python bridge.py
            if ($LASTEXITCODE -ne 42) { break }
            Start-Sleep -Seconds 1
        }
    } finally {
        Remove-Item Env:AG_BRIDGE_LOOP -ErrorAction SilentlyContinue
    }
}
```

---

## Komut özeti

| Komut | Ne işe yarar |
| :--- | :--- |
| `/yardim` (`/start`) | Komut listesini gösterir ve mesajı sohbete sabitler |
| `/durum` | Bağlı IDE penceresini ve sohbet kutusunu kontrol eder |
| `/model` | Modelleri ve seviyeleri listeler, `/model <no>` ile değiştirir |
| `/ekran` | IDE penceresinin o anki ekran görüntüsünü yollar (arka planda veya simge durumunda olsa bile) |
| `/asagi_kaydir` | IDE sohbetini tek seferde 1.5 ekran aşağı kaydırır (`/asagi_kaydir 2` ile 2 ekran) |
| `/yukari_kaydir` | IDE sohbetini tek seferde 1.5 ekran yukarı kaydırır (`/yukari_kaydir 2` ile 2 ekran) |
| `/eklenti [no]` | Sohbetteki eklenti/kart butonlarını (`Add`, `Sign in`, `Enable` vb.) listeler veya tıklar |
| `/onayla` | Bekleyen `Accept` / `Run` / `Allow` butonuna tıklar |
| `/reddet` | Bekleyen onayı reddeder |
| `/sec <no> [metin]` | IDE soru kartında seçenek işaretler (`/sec 1`, `/sec 1,3`, `/sec 4 özel cevap`) |
| `/atla` | IDE soru kartındaki `Skip` butonuna tıklar |
| `/devam` | IDE soru kartındaki `Continue` / `Submit` butonuna tıklar |
| `/iptal` | IDE'de o an devam eden ajan işlemini durdurur |
| `/restart` | Köprüyü yeniden başlatır |
| *Düz metin* | Doğrudan IDE sohbetine yazılır, yanıt Telegram'a döner |

---

## Klasör içeriği

```text
.
├── bridge.py          # Telegram ve Antigravity CDP arasındaki ana köprü
├── baslat.bat         # Paket kontrolü, eski süreç temizliği ve otomatik başlatıcı
├── kapat.bat          # Çalışan köprü sürecini durdurur
├── requirements.txt   # Gerekli Python paketleri
├── .env.example       # Ortam değişkenleri için şablon
├── .gitignore         # .env ve geçici dosyaları dışarıda bırakır
├── gorseller/         # README içinde kullanılan ekran görüntüleri
└── README.md
```

---

## Sürüm notları ve çözülen hatalar

### v1.5.0
- **Eklenti / Kart Butonları (`Add`, `Sign in`, `Enable`, `Connect`, `Proceed`):** Ajan yanıtlarında çıkan `<plugin-card>` vb. kartlardaki butonlar otomatik algılanır ve Telegram'da doğrudan **tıklanabilir buton (Inline Keyboard)** olarak sorulur; ister mesajın altındaki butona dokunarak ister `/eklenti` / `/eklenti 1` komutuyla IDE'de tıklanabilir.
- **Ardışık Adım (`Add` → `Sign in`) ve Onay Penceresi Takibi:** `Add` tıklandıktan sonra kart `Sign in` durumuna geçtiğinde tüm uzun yanıt tekrar gönderilmeden doğrudan yeni `🔑 Sign in` butonu düşer; IDE onay diyalogu (`Allow` / `Open`) açılırsa da tıklanabilir `✅ Onayla` / `❌ Reddet` butonları gelir.

### v1.4.0
- **Arka planda ve simge durumunda ekran görüntüsü (`/ekran`):** Antigravity IDE başka pencerenin arkasında veya görev çubuğuna küçültülmüş olsa bile doğrudan CDP `Page.captureScreenshot` (ve gerekirse odağı çalmadan geçici geri getirme) ile anlık ekran görüntüsü alınır.
- **1.5 ekran kaydırma (`/asagi_kaydir`, `/yukari_kaydir`):** IDE sohbetini tek seferde 1.5 ekran aşağı veya yukarı kaydıran komutlar `/yardim` listesine ve Telegram menüsüne eklendi (isteğe bağlı katsayı destekler: `/asagi_kaydir 2`, `/yukari_kaydir 2`).

### v1.3.0
- **PC sohbetleri de Telegram'a düşer:** Telegram'dan uzun süre mesaj atmasan bile bilgisayardan IDE'de başlattığın sohbetlerin yanıtları, onay butonları ve çoktan seçmeli soru kartları arka plan izleyicisiyle otomatik olarak Telegram'a iletilir.

### v1.2.0
- **Çoktan seçmeli IDE soruları Telegram'a geliyor:** Ajan `Waiting for user input` (tek veya çok sayfalı `1/2`, `2/2` soru kartı) açtığında soru ve numaralı seçenekler doğrudan Telegram'a bildirim olarak düşer.
- **Uzaktan yanıtlama komutları:** `/sec <no>` (veya çoklu `/sec 1,3`, özel metin `/sec 4 ...`), `/atla` (`Skip`) ve `/devam` (`Continue`/`Submit`) komutları eklendi.

### v1.1.0
- **İptal sonrası kilitlenme giderildi:** IDE tarafında işlem iptal edildiğinde (`User cancelled agent execution`) veya ajan boş dönüp durduğunda köprüdeki bekleme döngüsü artık hemen çıkıyor ve kilidi bırakıyor. Önceden ilk iptalden sonra sonraki mesajlar uzun süre kuyrukta bekliyordu.
- **`/iptal` kuyruğu da temizliyor:** Komut hem IDE'deki durdurma butonuna basıyor hem de o sırada kilit tutan ya da sırada bekleyen görevleri sonlandırıyor.
- **Sıra durum mesajı netleştirildi:** Önceki bir işlem devam ederken yeni mesaj gelirse önce sıraya alındığını yazıyor, mesaj IDE'ye gerçekten girince `"Antigravity IDE'ye iletildi, cevap bekleniyor..."` olarak güncelleniyor.

### v1.0.0
- **İlk kurulum ve `9222` otomatiği:** `baslat.bat` eksik paketleri kuruyor; `bridge.py` `.env` yoksa terminalden sorup oluşturuyor ve Antigravity'yi `--remote-debugging-port=9222` ile kendisi açabiliyor (normal modda açıksa onay alıp yeniden başlatıyor).
- **Editör odak güvenliği:** Sohbet kutusu seçilirken yanlışlıkla kod editörünün veya terminalin gizli `textarea` alanına odaklanıp açık dosyadaki kodu silme riski kaldırıldı (`is_box_focused` kontrolü eklendi; odak sohbet kutusunda değilse tuş gönderilmiyor).
- **Tam Telegram kontrolü:** `/durum`, `/model`, `/ekran`, `/onayla`, `/reddet`, `/iptal`, `/restart` komutları, 4000 karakterlik otomatik yanıt bölme ve uzun görevlerde 15 saniyede bir canlı durum güncellemesi.
