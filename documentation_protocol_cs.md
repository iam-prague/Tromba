# Komunikační protokol – síťový ovladač LED pásků APA102 (ESP32 + Ethernet)

Dokumentace komunikačního protokolu pro zákazníka a vývojáře.

- **Verze firmwaru:** 0.1.18
- **Platná pro:** Olimex ESP32-POE (výchozí) i WT32-ETH01 v1.4
- **Stav:** odpovídá nasazenému (shipping) firmwaru

---

## 1. Úvod a účel

Zařízení je síťový ovladač jednoho LED pásku **APA102** (2 m, 144 LED/m,
celkem **288 LED**, varianta „day-white"). Je určeno pro velkou veřejnou
světelnou instalaci o délce cca 52 m, složenou z **≥ 27 sousedních modulů**;
každý modul řídí svůj vlastní 288-LED pásek.

Každý modul je samostatné síťové zařízení, které:

- se připojuje do sítě přes **Ethernet** (kabelové, ne Wi-Fi),
- získává IP adresu přes **DHCP**,
- je adresováno pomocí své **MAC adresy** (ne IP), takže obnovení DHCP
  zápůjčky nevadí,
- naslouchá na pěti **UDP** portech a odpovídá na dotazy zjišťování (discovery).

Řídicí počítač (master) posílá modulům povely přes UDP. Typické scénáře:

- spuštění **animace „stopy" (trail)** – světelný impuls projíždějící po pásku,
  spouštěný např. detekcí pohybu na masteru,
- nastavení **globálního jasu** celé instalace,
- přímé vykreslení **rámce pixelů** (raw) pro libovolný obrazec,
- **zjištění a monitoring** zařízení v síti (inventura, stav, diagnostika),
- konfigurace **nouzového zobrazení** při výpadku síťového spojení.

**Návrhové zásady – odolnost a spolehlivost**

Firmware je laděný na provoz ve velké, rušné a ne vždy spolehlivé síti a na
napájecí větvi, která při studeném startu nemusí být ideální. Z toho plynou
klíčové vlastnosti návrhu:

- **Adresace přes MAC, ne IP.** Identitou modulu je jeho MAC adresa, takže
  obnovení DHCP zápůjčky (změna IP) nic nerozbije. MAC filtr navíc zahodí cizí
  pakety na sdílené sběrnici – modul reaguje jen na to, co patří jemu.
- **Deduplikace paketů.** UDP nezaručuje doručení, takže master smí důležité
  pakety klidně poslat několikrát; modul opakování rozpozná a povel provede jen
  jednou (viz kap. 7). Opakování kvůli spolehlivosti tedy nevede k dvojímu
  spuštění.
- **Animace malými pakety.** Stopa se spustí jediným 14bajtovým paketem a pak
  běží **autonomně přímo na modulu** (360 snímků/s). Master nemusí do každého
  modulu streamovat obraz po jednotlivých snímcích – to zásadně snižuje síťovou
  zátěž celé instalace. Přímé vykreslení pixel po pixelu (raw, port 1002)
  zůstává k dispozici pro libovolný obrazec.
- **Nouzový režim (failsafe).** Pro každý modul lze nastavit, co zobrazí při
  výpadku spojení (port 1004, uloženo trvale v NVS). Segment tak nikdy nezůstane
  „potichu zhasnutý" a offline modul je vizuálně rozpoznatelný.
- **Odolný start a samodiagnostika.** Modul po zapnutí provádí test pásku a má
  vestavěnou diagnostiku napájení i spojení – viz kapitola 14.

> **Poznámka k bezpečnosti protokolu:** protokol je navržen pro **důvěryhodnou
> uzavřenou LAN**. Neobsahuje šifrování ani autentizaci; jedinou ochranou proti
> chybně adresovaným paketům je filtr MAC adresy. Zařízení nesmí být vystaveno
> do veřejné sítě.

---

## 2. Základní principy komunikace

| Vlastnost | Popis |
|---|---|
| Transport | UDP (bez záruky doručení, bez navázání spojení) |
| Adresace zařízení | 6bajtová **MAC adresa** v hlavičce každého paketu |
| Přidělení IP | DHCP |
| Pořadí bajtů | vícebajtová číselná pole jsou **little-endian** |
| Spolehlivost | master smí pakety opakovat; modul potlačuje duplicity (viz kap. 7) |
| Objevení v síti | broadcast dotaz na port 1001 → JSON odpověď broadcastem na port 2001 |

Protože UDP nezaručuje doručení, master může důležité pakety **poslat
vícekrát**. Firmware proti tomu nasazuje deduplikaci (kap. 7), takže opakovaný
identický paket během krátkého okna nezpůsobí dvojí provedení povelu.

---

## 3. Přehled UDP portů

| Port | Konstanta ve firmwaru | Směr | Funkce | Filtr MAC |
|---|---|---|---|---|
| **1000** | `UDP_PORT_TRAIL` | příchozí | Spuštění animace stopy (trail) | ano |
| **1001** | `UDP_PORT_INFO` | příchozí | Dotaz zjišťování (discovery request) | **ne** |
| **1002** | `UDP_PORT_RAW` | příchozí | Přímý rámec pixelů (raw frame) | ano |
| **1003** | `UDP_PORT_BRIGHT` | příchozí | Globální jas | ano |
| **1004** | `UDP_PORT_FAILSAFE` | příchozí | Konfigurace nouzového režimu | ano |
| **2001** | `UDP_PORT_INFO_RESPONSE` | odchozí | JSON odpověď zjišťování (broadcast) | – |

> **Důležité:** odpověď zjišťování se vysílá na **port 2001**, nikoli zpět na
> port 1001. Kdyby zařízení odpovídalo na 1001, vyvolala by odpověď jednoho
> modulu reakci všech ostatních modulů na sběrnici (řetězová reakce). Oddělený
> odpovědní port tomu zabraňuje.

---

## 4. Společná hlavička: prefix MAC adresy

**Každý** paket na portech 1000, 1002, 1003 a 1004 začíná **6 binárními bajty**
MAC adresy cílového zařízení (přesně tak, jak ji modul hlásí přes
`ETH.macAddress()`, tj. v běžném pořadí, nejvýznamnější bajt první).

```
+--------+--------+--------+--------+--------+--------+----------------------+
| MAC[0] | MAC[1] | MAC[2] | MAC[3] | MAC[4] | MAC[5] |  tělo paketu …       |
+--------+--------+--------+--------+--------+--------+----------------------+
   \_________________ 6 bajtů ____________________/    \___ podle portu ___/
```

- Pokud MAC v paketu **neodpovídá** MAC zařízení, modul paket **zahodí**.
- **Výjimka: port 1001 (discovery) filtr MAC ignoruje** – odpoví na jakýkoli
  neprázdný datagram. Díky tomu lze objevit moduly, jejichž MAC ještě neznáme.

Broadcastem (cílová IP `255.255.255.255`) lze jedním paketem adresovat všechny
moduly v podsíti – ale díky prefixu MAC zareaguje jen ten správný modul.

---

## 5. Detailní popis paketů

Velikosti uvádějí **celý UDP payload včetně 6bajtového prefixu MAC**.
Offsety v tabulkách těla jsou relativní k **začátku těla** (tj. za prefixem MAC).

### 5.1 Port 1000 – Trail (animace stopy)

Spustí jednorázovou animaci světelné stopy projíždějící po pásku.

- **Celková velikost:** 14 bajtů (6 MAC + 8 tělo)

| Offset (tělo) | Pole | Typ | Popis |
|---|---|---|---|
| 0–1 | `total` | uint16 LE | Celková délka stopy v pixelech. Max = `MAX_TRAIL_LENGTH` (4608). Delší se zahodí. |
| 2 | `buildup` | uint8 | Délka náběžné hrany (rozsvícení) v px |
| 3 | `falloff` | uint8 | Délka sestupné hrany (zhasínání) v px |
| 4 | `black` | uint8 | Klidová úroveň / pozadí (0–255) |
| 5 | `white` | uint8 | Vrcholová úroveň plata (0–255) |
| 6 | `speed` | uint8 | Index rychlostní křivky (viz kap. 9.1) |
| 7 | `reverse` | uint8 | 0 = výchozí směr, ≠ 0 = obrácený směr |

**Pravidla validace (jinak je paket zahozen):**

- `total > MAX_TRAIL_LENGTH (4608)` → zahodit,
- `buildup + falloff > total` → zahodit.

Délka plata se dopočítá: `plato = total − buildup − falloff`.

**Chování:**

- Tvar stopy je: náběh (`black → white`) → plato (`white`) → sestup
  (`white → black`), zbytek pásku je na úrovni `black`.
- Probíhá-li již animace, příchozí trail paket se **ignoruje** (animace vždy
  doběhne, pravidlo „ignore until idle").
- Spuštění stopy **zruší** případný uložený raw rámec (port 1002), takže po
  skončení animace pásek přejde na klidovou úroveň `black`, nikoli zpět na
  starý raw rámec.
- Podrobně k rychlosti, směru, inverzi (noční režim) a stopám přes více pásků
  viz kapitola 9.

### 5.2 Port 1001 – Discovery (zjišťování zařízení)

Slouží k nalezení modulů v síti a ke čtení jejich stavu.

- **Dotaz:** jakýkoli **neprázdný** UDP datagram na port 1001. Obsah nezáleží
  (zvykově se posílá ASCII `ping`). **Filtr MAC se neuplatňuje.**
- **Odpověď:** modul vyšle **JSON** (viz kap. 6) **broadcastem** na
  `255.255.255.255:2001`.
- **Omezení frekvence:** modul odpoví nejvýše jednou za
  `INFO_REPLY_MIN_INTERVAL_MS` (100 ms), aby záplava dotazů nezahltila
  vysílací frontu.

Tip: broadcastem dotazu na `255.255.255.255:1001` lze najednou „sečíst" všechny
moduly v podsíti.

### 5.3 Port 1002 – Raw (přímý rámec pixelů)

Zobrazí libovolný obrazec – hodnota každého pixelu zvlášť.

- **Celková velikost:** 870 bajtů (6 MAC + 864 dat)
- **Tělo:** `3 × NUM_LEDS = 864` bajtů ve formátu `[px0_R, px0_G, px0_B,
  px1_R, px1_G, px1_B, …]`.

| Offset (tělo) | Pole | Popis |
|---|---|---|
| 0 … 863 | pixelová data | 288 trojic bajtů (R, G, B) |

**Chování:**

- Pásek je „day-white" (jednobarevný), takže pořadí kanálů R/G/B je z hlediska
  výsledku **kosmetické** – rozhoduje hodnota jasu pixelu.
- Rámec zůstává zobrazen, dokud nepřijde **další** raw rámec, nebo dokud se
  nespustí trail (port 1000), který uložený raw rámec zahodí.
- Na výsledek se vždy aplikuje globální jas (port 1003).

### 5.4 Port 1003 – Brightness (globální jas)

Nastaví cílovou úroveň globálního jasu celé instalace.

- **Celková velikost:** 8 bajtů (6 MAC + 2 tělo)

| Offset (tělo) | Pole | Typ | Popis |
|---|---|---|---|
| 0–1 | `target` | uint16 LE | Cílový jas 0–765 (`MAX_BRIGHTNESS`), nad 765 se ořízne |

**Chování:**

- Jas se k cílové hodnotě posouvá **plynule**, o ±1 krok za snímek
  (neblokující), takže přechod je vizuálně hladký, ne skokový.
- Rozsah 0–765 (= 3 × 255) využívá tříkanálové „schodiště" pro jemné stupně,
  viz kapitola 10.
- Výchozí jas po startu firmwaru: `DEFAULT_BRIGHTNESS = 765` (plný).

### 5.5 Port 1004 – Failsafe (nouzové zobrazení při výpadku spojení)

Nastaví, co má pásek zobrazit, když **vypadne Ethernet spojení**.

- **Celková velikost:** 9 bajtů (6 MAC + 3 tělo)

| Offset (tělo) | Pole | Typ | Popis |
|---|---|---|---|
| 0–1 | `led_count` | uint16 LE | Počet rozsvícených LED při výpadku (ořízne se na `NUM_LEDS`) |
| 2 | `brightness` | uint8 | Jas těchto LED (0–255) |

**Chování:**

- Hodnota se **uloží do NVS (energeticky nezávislá paměť)** a **přežije
  restart**.
- Příjem paketu **nezmění živý obraz** na pásku – nastavení se projeví výhradně
  tehdy, když je spojení **dole** (viz priorita zdrojů, kap. 8).
- Jas nouzového režimu se aplikuje **přímo** a **obchází globální jas** (port
  1003), aby dříve nastavený `jas = 0` nezhasil diagnostický indikátor.
- **Výchozí hodnota před prvním nastavením** (čistý čip): `led_count = 3`,
  `brightness = 5` – slabý indikátor „modul žije, ale je offline". Po nastavení
  přes tento port se používají uložené hodnoty. Podrobně viz kap. 14.3.

---

## 6. Odpověď zjišťování (JSON)

Po dotazu na port 1001 modul vyšle broadcastem na **port 2001** JSON objekt.
Příklad:

```json
{
  "serial": "ESP32-7CDFA1B2C3D4",
  "mac": "7C:DF:A1:B2:C3:D4",
  "ip": "192.168.1.87",
  "sketch_version": "0.1.18",
  "sketch_built": "May 25 2026 18:05:00",
  "idf_version": "v4.4.6",
  "arduino_core": "2.0.14",
  "num_leds": 288,
  "fps": 358.6,
  "brightness": 520,
  "brightness_target": 600,
  "uptime_ms": 123456,
  "free_heap": 211400,
  "link_up": true,
  "failsafe_leds": 3,
  "failsafe_brightness": 5,
  "reset_reason": "POWERON",
  "boot_attempts": 0
}
```

| Pole | Význam |
|---|---|
| `serial` | Sériové číslo odvozené z eFuse MAC čipu (`ESP.getEfuseMac()`) |
| `mac` | MAC adresa zařízení (klíč pro adresaci) |
| `ip` | Aktuální IP adresa (z DHCP) |
| `sketch_version` | Verze firmwaru (`BUILD_VERSION`) |
| `sketch_built` | Datum a čas překladu firmwaru |
| `idf_version` | Verze ESP-IDF |
| `arduino_core` | Verze ESP32 Arduino core |
| `num_leds` | Počet LED na pásku (288) |
| `fps` | Klouzavý průměr snímkové frekvence za poslední 1 s |
| `brightness` | Aktuální úroveň jasu (0–765) |
| `brightness_target` | Cílová úroveň jasu |
| `uptime_ms` | Doba běhu od startu v ms |
| `free_heap` | Volná paměť (bajty) |
| `link_up` | Stav Ethernet spojení (u přijaté odpovědi vždy `true`) |
| `failsafe_leds` | Uložený `led_count` pro nouzový režim (port 1004) |
| `failsafe_brightness` | Uložený jas nouzového režimu |
| `reset_reason` | Příčina posledního restartu (`BROWNOUT` = problém s napájením) |
| `boot_attempts` | Počítadlo pokusů startovacího dohledu; **0 = zdravý start** (po navázání linky se vynuluje), nenulové = dohled musel zasáhnout (až `BOOT_MAX_ATTEMPTS` = 3) |

Diagnostický tip: `reset_reason = "BROWNOUT"` nebo **nenulové** `boot_attempts`
signalizují potíže s napájecí větví / studeným startem daného modulu.

---

## 7. Deduplikace paketů

Protože UDP nezaručuje doručení, master smí důležité pakety opakovat. Aby
opakování nezpůsobilo dvojí provedení povelu, firmware si pro **každý port**
pamatuje:

- **FNV-1a 32bitový hash** celého naposledy přijatého paketu,
- časové razítko příjmu.

Příchozí paket se **zahodí jako duplicita**, pokud má na témže portu stejný
hash jako předchozí a dorazil dříve než `DEDUP_WINDOW_MS` (**50 ms**) po něm.

Důsledek pro mastera: stejný povel poslaný 2–3× rychle za sebou se provede
jen jednou. Má-li se povel provést znovu, buď změňte obsah paketu, nebo
počkejte déle než 50 ms.

---

## 8. Priorita zdrojů obrazu

Pokud je aktivních více vstupů zároveň, modul vykresluje podle této priority
(od nejvyšší):

1. **Trail** – probíhá-li animace, má vždy přednost.
2. **Failsafe** – pouze pokud je **Ethernet spojení dole** (port 1004).
3. **Raw rámec** – poslední přijatý rámec z portu 1002 (pokud nějaký byl).
4. **Klid (idle)** – jednolitá výplň na úrovni `black` poslední stopy
   (po startu je to 0, tj. zhasnuto).

**Globální jas (port 1003) se aplikuje jako poslední** násobič na výsledek
kteréhokoli z výše uvedených zdrojů.

Po **startovacím testu pásku** (viz kap. 14.1) je pásek **zhasnutý**, dokud
nedorazí první trail nebo raw paket.

---

## 9. Parametry animace stopy (port 1000) podrobně

### 9.1 Rychlost (`speed`) – po částech lineární křivka

`speed` **není** přímo „pixelů za snímek", ale **index rychlostní křivky**.
Křivka má dvě poloviny, které se plynule navazují:

| Rozsah `speed` | Chování | Příklady |
|---|---|---|
| **0 – 15** (pomalá polovina) | posun o 1 px každých `(16 − speed)` snímků | `0` → 1 px / 16 snímků (nejpomalejší), `15` → 1 px / snímek |
| **15 – 255** (rychlá polovina) | posun o `(speed − 14)` px za snímek | `15` → 1 px/snímek, `16` → 2 px/snímek, `255` → 241 px/snímek |

- Obě poloviny se v bodě `speed = 15` setkávají (1 px za snímek), takže křivka
  je spojitá a monotónní.
- **`speed = 0` je platná hodnota** (nejpomalejší možná stopa), nikoli chyba.
- Snímková frekvence je cílově `TARGET_FPS = 360` snímků/s.

### 9.2 Tvar stopy (`total`, `buildup`, `falloff`, `black`, `white`)

```
 jas
 white|            ________________
      |           /                \
      |          /                  \
 black|_________/                    \___________
      |   <-buildup->|<-- plato -->|<-falloff->
      0=čelo (head)                          konec (tail)
```

- `buildup` – délka náběhu z `black` na `white` (čelo stopy).
- `falloff` – délka sestupu z `white` na `black` (konec stopy).
- `plato = total − buildup − falloff` – konstantní úsek na úrovni `white`.

### 9.3 Směr a `reverse`

- Ve výchozím stavu vstupuje **čelo stopy** na pixelu `NUM_LEDS−1` a vychází
  na pixelu 0 (stopa jede „zprava doleva" v pořadí indexů LED).
- `reverse ≠ 0` obrátí směr za běhu (čelo vstoupí na pixelu 0). Slouží ke
  kompenzaci pásku fyzicky otočeného o 180° při instalaci, **bez** nutnosti
  přehrát firmware.
- Konstanta `REVERSE_DIRECTION` v `config.h` umožňuje totéž napevno při překladu.

### 9.4 Inverze (noční / denní režim)

Inverze je **implicitní**, bez zvláštního příznaku:

- `white > black` → světlý impuls na tmavém pozadí (denní režim),
- `black > white` → tmavý impuls na světlém pozadí (noční režim).

Po dokončení animace zůstává pásek na úrovni `black` z daného paketu.

### 9.5 Stopy přes více pásků (multi-strip)

Jedna logická stopa může být **delší než jeden 288-LED pásek**. Příklad:
`total = 1152` odpovídá stopě dlouhé jako čtyři pásky.

- Každý modul, přes který stopa „prochází", uloží **celý tvar stopy** a animuje
  ho přes své vlastní 288-px okno.
- **Plynulý přechod přes hranice modulů** zajišťuje master tím, že jednotlivým
  modulům posílá spouštěcí pakety **časově posunuté** tak, aby na sebe výřezy
  navazovaly.
- Animace na modulu skončí, až čelo i konec stopy zcela projedou jeho oknem
  (vnitřně při `okno ≥ NUM_LEDS + total`), takže dlouhé stopy doběhnou plynule
  bez „cuknutí" do klidového stavu.
- Horní mez `total` je `MAX_TRAIL_LENGTH = 16 × NUM_LEDS = 4608` px (cca 32 m),
  což dává rezervu i pro stopu přes většinu instalace.

---

## 10. Globální jas – tříkanálové schodiště

Cílová úroveň `target` (0–765) z portu 1003 se převádí na trojici násobičů
(R, G, B), aby bylo dosažitelných 766 jemných stupňů jasu:

```
base = úroveň / 3
rem  = úroveň % 3
R = base
G = base + (rem >= 2 ? 1 : 0)
B = base + (rem >= 1 ? 1 : 0)
```

Pro každou LED se výsledný kanál spočítá jako `hodnota_pixelu × R / 255`
(obdobně pro G a B). Tím se zachová tvar daný stopou/raw rámcem a zároveň se
aplikuje jemný globální jas. Aktuální úroveň se k cílové posouvá o ±1 za snímek.

---

## 11. Endianness, konstanty a limity

| Konstanta | Hodnota | Význam |
|---|---|---|
| `NUM_LEDS` | 288 | Počet LED na pásku |
| `MAX_TRAIL_LENGTH` | 4608 (16 × 288) | Maximální délka stopy v px |
| `MAX_BRIGHTNESS` | 765 (3 × 255) | Maximální globální jas |
| `DEFAULT_BRIGHTNESS` | 765 | Jas po startu |
| `DEDUP_WINDOW_MS` | 50 | Okno deduplikace (ms) |
| `INFO_REPLY_MIN_INTERVAL_MS` | 100 | Min. odstup odpovědí discovery (ms) |
| `TARGET_FPS` | 360 | Cílová snímková frekvence |
| `MAC_LEN` | 6 | Délka prefixu MAC (bajty) |
| `BOOT_MAX_ATTEMPTS` | 3 | Max. počet restartů startovacího dohledu (viz kap. 14.1) |
| `NET_HEARTBEAT_MS` | 5000 | Perioda diagnostického „heartbeat" výpisu (ms) |

**Velikosti paketů (celý payload včetně MAC):**

| Port | Velikost | Skladba |
|---|---|---|
| 1000 trail | 14 B | 6 MAC + uint16 `total` + 6× uint8 |
| 1002 raw | 870 B | 6 MAC + 864 (3 × 288) |
| 1003 brightness | 8 B | 6 MAC + uint16 |
| 1004 failsafe | 9 B | 6 MAC + uint16 + uint8 |
| 1001 discovery (dotaz) | ≥ 1 B | libovolný neprázdný obsah |

- Vícebajtová pole jsou **little-endian** (`total`, `target`, `led_count`).
- MAC je bajtový proud v běžném pořadí (nejvýznamnější bajt první).
- Pakety s **nesprávnou délkou** pro daný port se zahodí.

---

## 12. Příklady použití

V adresáři `tools/` jsou referenční nástroje (Python 3, pouze standardní
knihovna):

| Nástroj | Účel |
|---|---|
| `test_client.py` | CLI / interaktivní klient – všechny porty (trail, raw, brightness, failsafe, discovery) + zátěžové testy |
| `test_client_web.py` | Webové rozhraní pro tytéž funkce + výpis odeslaných paketů v hex |
| `discover_devices.py` | Zjištění zařízení v síti, zápis `devices.json` |

Vybrané příklady CLI:

```sh
# Spuštění stopy (denní režim, světlý impuls na tmavém pozadí)
py -3 test_client.py trail --total 80 --buildup 15 --falloff 15 \
                           --black 0 --white 255 --speed 16 --reverse 0

# Noční režim (tmavý impuls na světlém pozadí)
py -3 test_client.py night

# Stopa přes čtyři pásky
py -3 test_client.py trail --total 1152 --buildup 60 --falloff 60 --speed 16

# Globální jas na 50 %
py -3 test_client.py bright 384

# Nouzový režim: při výpadku spojení 3 LED se slabým jasem (uloží se do NVS)
py -3 test_client.py failsafe 3 8

# Zjištění zařízení v síti (jednorázově, zápis devices.json)
py -3 discover_devices.py

# Průběžné zjišťování po 1 s a postupné plnění devices.json: připojujte moduly
# jeden po druhém a každý nově objevený se přidá (Ctrl+C ukončí)
py -3 discover_devices.py --continuous --merge

# Průběžné zjišťování + po každém kole poslat krátkou testovací stopu na všechny
# nalezené moduly (vizuální kontrola „svítí každý pásek?")
py -3 discover_devices.py --continuous --test
```

Volby nástroje `discover_devices.py`:

| Volba | Význam |
|---|---|
| `--continuous` | Opakuje zjišťování každou `--interval` sekundu (výchozí 1 s) až do Ctrl+C; po každém kole přepíše výstupní soubor. |
| `--merge` | Slučuje s existujícím souborem místo přepsání. V průběžném režimu **akumuluje** všechny moduly viděné napříč koly – tak postupně zachytíte celou sběrnici. |
| `--test` | Po každém kole pošle krátkou testovací stopu (`total=9, buildup=3, falloff=3, white=255, speed=16`) na port 1000 každého nalezeného modulu (unicast na jeho IP, s prefixem jeho MAC). |
| `--interval` | Délka jednoho kola v průběžném režimu (s); zároveň slouží jako poslechové okno. |
| `--target` | Cíl dotazu (výchozí broadcast `255.255.255.255`); lze zadat konkrétní IP. |

Ruční sestavení trail paketu (Python, ukázka kódování):

```python
import socket, struct
MAC = bytes.fromhex("D4E9F4A2490F")          # 6 bajtů, MAC zařízení
total, buildup, falloff, black, white, speed, reverse = 80, 15, 15, 0, 255, 16, 0
payload = MAC + struct.pack("<H", total) + bytes(
    [buildup, falloff, black, white, speed, reverse])   # 14 bajtů celkem
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.sendto(payload, ("10.0.1.94", 1000))
```

---

## 13. Poznámky pro vývojáře

- **Adresace přes MAC, ne IP.** IP se může změnit (DHCP). Stabilní identita je
  MAC; nejdřív si zjistěte mapu MAC → IP přes discovery (port 1001 → 2001).
- **Discovery odpovídá na port 2001**, ne 1001. Posluchač musí být navázán na
  UDP 2001. Pozor: na jednom hostiteli může port 2001 obsadit jen jeden
  proces (např. `discover_devices.py` a webový klient se o něj „perou").
- **Filtr MAC** chrání před cizími pakety na sdílené sběrnici. Jedinou výjimkou
  je port 1001.
- **Deduplikace (50 ms)** – pro opakované provedení téhož povelu změňte obsah
  paketu nebo počkejte > 50 ms.
- **Validace** – nesprávná délka paketu nebo nesmyslné hodnoty (`total` nad
  limit, `buildup + falloff > total`) vedou k tichému zahození paketu.
  Diagnostiku poskytuje sériová konzole (115200 Bd) a počítadla v „heartbeat"
  výpisu.
- **`speed`** je index křivky, ne px/snímek (viz 9.1); `0` je platná hodnota.
- **Failsafe (1004)** se projeví jen při výpadku spojení a ukládá se do NVS;
  příjem paketu nikdy nezmění živý obraz.
- **Dvě desky.** Firmware podporuje Olimex ESP32-POE (výchozí) i WT32-ETH01 v1.4
  – volí se makrem `BOARD_*` v `config.h`. Síťový protokol je na obou totožný;
  liší se jen piny PHY a LED (Olimex DATA=GPIO32/CLK=GPIO33, WT32 DATA=GPIO2/
  CLK=GPIO4).
- **Společná zem.** Napájení pásku z UBEC 5 V; zem UBEC musí být spojena se zemí
  řídicí desky.

---

## 14. Startovací sekvence a diagnostika

Firmware je navržen tak, aby šel uvést do provozu a diagnostikovat i bez
připojeného počítače – řada problémů (špatné napájení, nezapojený pásek,
nefunkční síť) je rozpoznatelná pouhým pohledem na pásek.

### 14.1 Startovací sekvence

Po každém zapnutí proběhne tato posloupnost:

1. **Vypnutí hlídače podpětí (brown-out).** Úplně první krok. Kaskádované
   napájení instalace (220 V → 42 V → 5 V) při náběhu stoupá pomalu a hlídač
   podpětí by jinak modul uvěznil ve smyčce restartů; po ustálení napětí už
   ochrana potřeba není.
2. **Kontrolka „firmware běží".** Hned po inicializaci pásku, a **ještě před**
   dotykem na Ethernet, se rozsvítí **pixel 0 slabě bíle `(8,8,8)`** a svítí po
   celou dobu ustalovacího zpoždění (~1,5 s). Je to jednoznačný signál „firmware
   naběhl", nezávislý na síti; zároveň jde o malý zátěžový test, který ustálí
   napájecí větev před proudově náročnou inicializací PHY.
3. **Inicializace sítě.** Modul provede reset PHY (podle desky) a spustí
   Ethernet; čeká až 8 s na přidělení IP přes DHCP.
4. **Dohled nad startem.** Pokud se spojení nenavázalo, modul se restartuje a
   zkusí to znovu (napájecí větev bývá při každém dalším pokusu stabilnější).
   Po `BOOT_MAX_ATTEMPTS` (3) neúspěšných pokusech to vzdá a pokračuje dál –
   pásek pak vykreslí nouzový režim (viz 14.3). Počet pokusů nese pole
   `boot_attempts` v odpovědi zjišťování; po úspěšném navázání linky se vynuluje
   (zdravý modul tedy hlásí `boot_attempts = 0`).
5. **Test pásku (přejezd).** Modul automaticky spustí **jednopixelovou stopu
   o jasu 3, která přejede celý pásek** rychlostí 1 px/snímek (~0,8 s při
   360 fps). Instalatér tak na každém modulu ověří, že **všechny LED svítí a
   jsou správně zapojené**. Probíhá při každém zapnutí.
6. **Běžný provoz.** Po přejezdu přejde pásek do klidu (zhasnuto na úrovni
   `black`, po startu 0) a čeká na první trail nebo raw paket.

Vizuální diagnostika bez nástrojů:

- **svítí pixel 0** → firmware běží (jakákoli další závada je až po startu);
- **proběhne přejezd celého pásku** → všechny LED jsou zapojené a napájené;
- **pásek vůbec nesvítí** → čip uvázl ještě před naším kódem (typicky napájení),
  pomůže jen hardwarový zásah.

### 14.2 Diagnostika za běhu

- **Sériová konzole (115200 Bd)** vypíše při startu konfiguraci desky a poté
  periodicky (po `NET_HEARTBEAT_MS` = 5 s) „heartbeat": volnou paměť, stav linky
  a pro každý port počítadla `rx / accepted / dropped(len, mac, dup, other)`.
  Z jediného řádku je vidět, zda modul pakety přijímá a proč je případně
  zahazuje.
- **Odpověď zjišťování (JSON, kap. 6)** nese `fps`, `uptime_ms`, `free_heap`,
  `link_up`, stav failsafe, verze firmwaru a startovací diagnostiku
  `reset_reason` / `boot_attempts`. `reset_reason = "BROWNOUT"` nebo nenulové
  `boot_attempts` ukazují na potíže s napájením či studeným startem.
- **Hlídač zaseknutí (stall watchdog).** Pokud se po náporu vadných paketů
  zasekne příjem (žádný paket po dobu 15 s, ač je linka nahoře a předtím provoz
  byl), modul sám znovu otevře UDP sokety a příjem obnoví.

### 14.3 Chování při výpadku LAN (failsafe)

Když je **Ethernet spojení dole** a zrovna neběží animace stopy, pásek vykreslí
**nastavený nouzový obrazec**: prvních `led_count` LED rozsvítí na uloženém
jasu, zbytek zhasne (priorita zdrojů viz kap. 8 – failsafe je hned pod stopou,
nad raw i klidem).

- Nastavuje se přes **port 1004**, ukládá se do NVS a **přežije restart**.
- Jas nouzového režimu se aplikuje **přímo** a **obchází globální jas** (port
  1003), takže dříve nastavený `jas = 0` diagnostický indikátor nezhasí.
- **Výchozí hodnota před prvním nastavením** (čistý čip): `led_count = 3`,
  `brightness = 5` – slabý indikátor „modul žije, ale je offline".
- Pokud spojení po startu vůbec nenaběhne (dohled nad startem to po 3 pokusech
  vzdá), je právě tento nouzový obrazec to, co na pásku uvidíte.
