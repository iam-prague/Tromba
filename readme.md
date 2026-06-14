# Nástroje a testovací skripty – dokumentace (`tools/`)

Dokumentace pomocných skriptů pro zprovoznění, ovládání a diagnostiku
instalace síťových LED ovladačů APA102.

- **Platí pro firmware:** 0.1.18


---

## Obsah adresáře

| Soubor | Typ | Účel |
|---|---|---|
| `discover_devices.py` | Python skript | Nalezení a inventura modulů v síti, zápis `devices.json` |
| `test_client.py` | Python skript | Klient příkazové řádky + interaktivní menu – všechny funkce + zátěžové testy |
| `test_client_web.py` | Python skript | Webové rozhraní k týmž funkcím, s živým logem a hromadným rozesláním |
| `test_discovered_web.py` | Python skript | Webový panel „jeden řádek = jeden modul" nad `devices.json` – **mapování rozložení instalace** |
| `animate.py` | Python skript | Souvislá animace stopy napříč více pásky (řídí časování spouštěcích paketů); zde nedokumentováno |

Detailně jsou popsány skripty pro zprovoznění a diagnostiku (kapitoly 1–4).
`animate.py` (řízení vlastní show) má samostatný účel a zde popsán není.

---

## Společné předpoklady

- **Python 3.8+** (skripty používají pouze standardní knihovnu, není potřeba
  `pip` ani žádné závislosti).
- Na Windows se Python spouští přes launcher **`py -3`**, na Linux/macOS
  obvykle `python3`. V příkladech níže používáme `py -3`.
- Počítač musí být na **stejné LAN / podsíti** jako moduly (kvůli broadcastu
  a UDP komunikaci).
- **Windows Firewall:** pro příjem odpovědí zjišťování (UDP **2001**) je třeba
  povolit příchozí UDP pro `python.exe` v profilu „Privátní". Bez toho dotaz
  odejde, ale odpověď se nezobrazí.
- **Port 2001 umí poslouchat jen jeden proces současně.** Discovery odpověď
  čtou `discover_devices.py`, `test_client.py`, `test_client_web.py` i
  `test_discovered_web.py` – nesmí běžet současně dva, jinak se o port „perou"
  a druhý ohlásí chybu navázání.

> **Pozn. k cílové adrese:** výchozí cílová IP ve skriptech je `10.0.1.94`,
> výchozí MAC `D4:E9:F4:A2:49:0F`. Reálné hodnoty zjistíte přes
> `discover_devices.py` a předáte parametry `--ip` / `--mac`, případně v
> webovém rozhraní.

---

## 1. `discover_devices.py` – zjištění a inventura zařízení

### Co dělá

Vyšle broadcast (nebo unicast) dotaz na port **1001**, naslouchá na portu
**2001** na JSON odpovědi modulů a sesbírané informace zapíše do souboru
`devices.json` (klíčováno podle MAC adresy). Port 1001 na straně firmwaru
ignoruje filtr MAC, takže jediným paketem lze „sečíst" všechny moduly v
podsíti, i když jejich MAC zatím neznáme.

Umí běžet jednorázově, nebo v **průběžném režimu** (`--continuous`), kdy
opakuje sken v daném intervalu, dokud jej nezastavíte (Ctrl+C). Volitelně
(`--test`) po každém skenu pošle každému nalezenému modulu krátkou **testovací
stopu**, takže rovnou vizuálně ověříte, že každý pásek svítí.

### Reálné využití a diagnostika

- **Prvotní inventura instalace:** po zapojení zjistí, kolik modulů je
  online, jejich MAC a aktuální IP (mapa MAC → IP pro master).
- **Mapa pro řídicí software:** výstupní `devices.json` slouží jako adresář
  zařízení pro master nebo další nástroje.
- **Monitoring a diagnostika:** v odpovědi je `fps`, `free_heap`, `uptime_ms`,
  `link_up`, `reset_reason`, `boot_attempts` – snadno odhalíte modul, který se
  restartoval kvůli podpětí (`reset_reason: "BROWNOUT"`) nebo opakovaně startuje
  (`boot_attempts > 1`), či má neobvykle nízký volný heap.
- **Sledování v čase:** s `--merge` se zachovají i moduly, které tentokrát
  neodpověděly, takže lze postupně doplňovat soupis napříč běhy.
- **Postupné zapojování / „kus po kuse":** `--continuous --merge` nechá běžet
  sken dokola a do `devices.json` přibývá každý modul, který kdy odpoví –
  ideální při zapojování modulů jeden po druhém.
- **Živá kontrola pásků:** `--continuous --test` po každém kole pošle testovací
  stopu všem nalezeným modulům – obejdete instalaci a vidíte, který pásek
  (ne)reaguje.

### Argumenty příkazové řádky

| Argument | Výchozí | Popis |
|---|---|---|
| `--target ADRESA` | `255.255.255.255` | Cíl dotazu. Broadcast najde všechny; unicast IP cílí na jeden modul (když je broadcast filtrovaný). |
| `--timeout SEKUNDY` | `3.0` | Jak dlouho naslouchat odpovědím (jednorázový režim). V režimu `--continuous` se ignoruje (okno určuje `--interval`). |
| `--probes POČET` | `3` | Kolik dotazů poslat na jeden sken (více = robustnější přes ztrátový UDP). |
| `--probe-gap SEKUNDY` | `0.3` | Rozestup mezi dotazy. |
| `--output CESTA` | `devices.json` | Kam zapsat výsledek (adresář se vytvoří). |
| `--merge` | vypnuto | Sloučit s existujícím souborem místo přepsání (zachová moduly, které neodpověděly; v `--continuous` kumuluje vše napříč koly). |
| `--continuous` | vypnuto | Opakovat sken každých `--interval` s až do Ctrl+C, po každém kole přepsat výstup. |
| `--interval SEKUNDY` | `2.0` | Délka jednoho kola v režimu `--continuous`; zároveň slouží jako poslechové okno daného kola. |
| `--test` | vypnuto | Po každém skenu poslat každému nalezenému modulu krátkou testovací stopu (vizuální kontrola, že pásek svítí). |
| `--quiet` | vypnuto | Potlačit průběžný výpis na konzoli (startovní blok s volbami se vypíše vždy). |

> **Testovací stopa (`--test`):** 14bajtový trail paket na port 1000 unicastem
> každému modulu (s jeho MAC, takže reaguje jen on). Parametry: `total=1,
> buildup=0, falloff=0, black=0, white=128, speed=8, reverse=1` – krátký jasný
> impuls projíždějící páskem. Funguje v jednorázovém i průběžném režimu.

### Konfigurační soubory

- **Výstup/vstup:** `devices.json` (nebo cesta z `--output`). Při `--merge`
  se čte i zapisuje, jinak se přepisuje. Zápis je atomický (přes dočasný
  soubor a přejmenování). Formát: pole `devices` (řazené dle MAC) s metadaty
  běhu; akceptuje i starší formát „dict podle MAC".
- Skript nemá vlastní konfigurační soubor; chování se řídí jen argumenty.

### Příklady

```sh
# 1) Základní inventura: broadcast, 3 s naslouchání, zapíše ./devices.json
py -3 discover_devices.py

# 2) Delší a důkladnější sken velké/ztrátové sítě (5 dotazů, 6 s)
py -3 discover_devices.py --probes 5 --timeout 6

# 3) Cílený dotaz na jeden modul, když je broadcast ve switchi filtrovaný
py -3 discover_devices.py --target 10.0.1.94

# 4) Postupné zapojování: nechte běžet a připojujte moduly jeden po druhém;
#    soubor postupně narůstá o všechny, kdo kdy odpověděl (Ctrl+C ukončí)
py -3 discover_devices.py --continuous --merge --output config\devices.json

# 5) Obchůzka instalace: každé 3 s sken + testovací stopa do všech nalezených
#    modulů → sledujte, který pásek se rozsvítí
py -3 discover_devices.py --continuous --interval 3 --test
```

---

## 2. `test_client.py` – klient příkazové řádky a interaktivní menu

### Co dělá

Univerzální nástroj pro odeslání kteréhokoli povelu na jeden modul a pro
zátěžové/odolnostní testy. Lze jej použít dvěma způsoby:

- **Interaktivní menu** (spuštění bez příkazu) – očíslované volby pro stopu,
  raw rámec, jas, failsafe, zjišťování i fuzz testy.
- **Jednorázové příkazy (CLI)** – pro skripty a rychlé akce.

Pokrývá všechny porty protokolu: trail (1000), discovery (1001 → 2001),
raw (1002), brightness (1003) i failsafe (1004).

### Reálné využití a diagnostika

- **Oživení pásku:** poslání jedné stopy ověří celý řetězec od sítě po SPI a
  LED (po startu je pásek zhasnutý, dokud nepřijde první paket).
- **Vizuální kontrola každé LED:** příkaz `raw dots` rozsvítí každou n-tou
  diodu – rychlá kontrola adresace a studených spojů.
- **Ladění animace:** ruční nastavení `total/buildup/falloff/black/white/speed/
  reverse` pro doladění vzhledu a směru stopy (včetně otočených pásků).
- **Ověření deduplikace:** příkaz `dedup` pošle 3 identické stopy do 50 ms –
  spustit se má jen jedna.
- **Odolnostní testy:**
  - `monkey` – 20 s „chaosu" (směs platných i vadných paketů) napříč porty;
    ověří, že firmware nespadne a po náporu stále odpovídá na discovery.
  - `monkey --invalid-only` – posílá jen pakety, které musí být odmítnuty
    (nemění obraz na pásku → bezpečné i pro citlivé napájení).
  - `reasonable` – simulace „rušné LAN" (1000 cizích MAC stop + 1 platná +
    1 dotaz na cyklus); ověří, že MAC filtr a dedup vše levně absorbují a
    přitom nepropásnou ten jeden platný paket.
- **Konfigurace nouzového režimu:** `failsafe` zapíše do NVS, co modul zobrazí
  při výpadku spojení.

### Globální argumenty

| Argument | Výchozí | Popis |
|---|---|---|
| `--ip ADRESA` | `10.0.1.94` | IP cílového modulu. |
| `--mac HEX` | `D4E9F4A2490F` | MAC cílového modulu (hex; oddělovače `:`/`-` se ignorují). |

Bez podpříkazu se spustí **interaktivní menu**.

### Podpříkazy a jejich argumenty

| Podpříkaz | Argumenty | Popis |
|---|---|---|
| `trail` | `--total` (80), `--buildup` (15), `--falloff` (15), `--black` (0), `--white` (255), `--speed` (16), `--reverse` (0/1) | Spustí stopu s danými parametry. |
| `night` | – | Zkratka: invertovaná stopa (`black 255 / white 0`). |
| `raw` | `pattern` (`gradient`/`all-on`/`off`/`dots`), `--value` (255) | Pošle raw rámec daného vzoru. |
| `bright` | `target` (0–765) | Nastaví globální jas. |
| `failsafe` | `led_count` (0–288), `brightness` (0–255) | Nastaví nouzové zobrazení (uloží do NVS). |
| `sweep` | – | Plynulý přejezd jasu 0 → 765 → 0. |
| `dedup` | – | Test deduplikace (3 identické stopy rychle za sebou). |
| `info` | – | Dotaz zjišťování a výpis JSON odpovědi. |
| `menu` | – | Otevře interaktivní menu (jako spuštění bez příkazu). |
| `monkey` | `--duration` (20), `--rate` (500), `--max-bright` (150), `--seed`, `--invalid-only` | 20s fuzz test napříč porty. |
| `reasonable` | `--rate` (500), `--seed` | Simulace rušné LAN (běží do Ctrl+C). |

> `--max-bright` omezuje jas **platných** paketů ve fuzz testu (ochrana proti
> podpětí na poddimenzovaném napájení); zvyšte na 255 až po ověření napájení.
> `--seed` zajistí reprodukovatelný běh.

### Konfigurační soubory

- Skript **nemá externí konfigurační soubor.** Výchozí cíl (IP, MAC) je dán
  konstantami na začátku souboru a přepisuje se argumenty `--ip` / `--mac`.

### Příklady

```sh
# 1) Oživení: denní stopa (světlý impuls na tmavém) na konkrétní modul
py -3 test_client.py --ip 10.0.1.94 --mac D4:E9:F4:A2:49:0F \
     trail --total 80 --buildup 15 --falloff 15 --black 0 --white 255 --speed 16

# 2) Kontrola adresace LED: každá 10. dioda svítí
py -3 test_client.py raw dots

# 3) Nastavení globálního jasu na ~50 %
py -3 test_client.py bright 384

# 4) Nouzový režim: při výpadku spojení 3 LED slabě (diskrétní „offline" indikátor)
py -3 test_client.py failsafe 3 8

# 5) Bezpečný odolnostní test (jen odmítané pakety, obraz se nemění), opakovatelný
py -3 test_client.py monkey --invalid-only --duration 30 --seed 42
```

---

## 3. `test_client_web.py` – webové testovací rozhraní

### Co dělá

Spustí lokální webový server a otevře v prohlížeči jednostránkové rozhraní,
kde jsou tlačítky dostupné všechny funkce (trail, raw, brightness, failsafe,
discovery) plus živý, rolovatelný **log odeslaných paketů (v hex)** a panel s
výsledky zjišťování. Vhodné pro obsluhu bez příkazové řádky.

### Reálné využití a diagnostika

- **Obsluha na místě:** přehledné klikací ovládání při zprovozňování instalace,
  bez nutnosti psát příkazy.
- **Hromadné rozeslání (fan-out):** do pole MAC se vloží **více adres (jedna na
  řádek)** a každé tlačítko pošle paket **každému** modulu ze seznamu – ideální
  pro řízení více segmentů najednou. Discovery se posílá jednou (ignoruje MAC).
- **Kontrola „na drátě":** každý odeslaný paket se vypíše v hex (`[TX] …`),
  takže lze ověřit přesný obsah a délku payloadu – užitečné pro ladění
  vlastního master softwaru nebo zachytávání/přehrávání paketů.
- **Vzdálená obsluha:** s `--host 0.0.0.0` lze rozhraní otevřít z jiného PC v
  síti (pozor na bezpečnost – jen v důvěryhodné LAN).
- **Dlouhoběžné úlohy:** sweep / monkey / reasonable se spouští a zastavují z
  UI (spravuje je jeden správce úloh, takže se navzájem nevylučují s rychlými
  akcemi).

### Argumenty příkazové řádky

| Argument | Výchozí | Popis |
|---|---|---|
| `--host ADRESA` | `127.0.0.1` | Rozhraní, na kterém server naslouchá. `0.0.0.0` = přístup z jiných PC. |
| `--port ČÍSLO` | `8080` | TCP port webového serveru. |
| `--no-browser` | vypnuto | Neotvírat automaticky prohlížeč. |

### Konfigurace chování (cíl: IP a MAC)

- Cílová **IP** a **seznam MAC** se nezadávají na příkazové řádce, ale
  **v samotném webovém rozhraní** (pole „IP" a textové pole „MACs", jedna na
  řádek; tlačítko Apply).
- Tato konfigurace je **držena jen v paměti** běžícího serveru (výchozí hodnoty
  `10.0.1.94` / `D4:E9:F4:A2:49:0F`); po restartu serveru se vrátí na výchozí –
  **neukládá se na disk.**
- Parametry dlouhoběžných úloh (duration, rate, max-bright, seed) se zadávají
  v UI.

### Příklady

```sh
# 1) Běžné spuštění: server na http://127.0.0.1:8080/, otevře prohlížeč
py -3 test_client_web.py

# 2) Zpřístupnění z jiného PC v síti, bez automatického otevření prohlížeče
py -3 test_client_web.py --host 0.0.0.0 --port 8080 --no-browser

# 3) Jiný port (když je 8080 obsazený)
py -3 test_client_web.py --port 9000
```

> Po otevření zadejte v rozhraní IP a (jednu či více) MAC adres a klikněte
> Apply. Pak fungují všechna tlačítka; každá akce se odešle každému modulu ze
> seznamu.

---

## 4. `test_discovered_web.py` – panel zařízení a mapování rozložení

### Co dělá

Načte inventuru, kterou vytvořil `discover_devices.py` (`devices.json`), a
zobrazí webovou tabulku, kde je **jeden řádek = jeden objevený modul** s jeho
pořadím, MAC, IP, broadcast adresou a verzí firmwaru. U každého řádku jsou
tlačítka, která cílí **právě na ten jeden modul**: Trail, Bright 50 %, Info,
All ON, All OFF. Nahoře jsou hromadná tlačítka „All devices" pro tytéž akce na
všech modulech najednou.

Na rozdíl od `test_client_web.py` (kde cíl zadáváte ručně) zde **cíle vznikají
automaticky** z `devices.json` – nemusíte znát ani opisovat MAC adresy.

### K čemu je nejužitečnější: mapování rozložení instalace

Toto je v praxi **nejdůležitější nástroj při určování pořadí (indexů)
segmentů** pro animaci. Instalace má ≥ 27 fyzických pásků, ale `devices.json`
je jen seznam – sám o sobě neříká, **který modul je fyzicky první, druhý…**.

Postup:

1. Spusťte panel nad aktuální inventurou.
2. Procházejte tabulku řádek po řádku a u každého klikněte **Trail** (nebo
   **All ON**).
3. Sledujte, **který fyzický pásek v prostoru se rozsvítí** – tím přiřadíte
   ke každému řádku (a jeho MAC) fyzickou pozici v instalaci.
4. Z tohoto mapování sestavíte správné pořadí MAC adres / indexů segmentů, které
   pak použije řídicí animace (např. `animate.py`), aby stopa plynule přecházela
   z pásku na pásek ve správném směru.

Tlačítko **All OFF** se hodí k „vynulování" mezi kroky, **Info** doplní živé
údaje (fps, jas, heap, verze) přímo do řádku.

### Cílení paketů (odpovídá protokolu firmwaru)

- **Stavové porty (Trail 1000, Brightness 1003, Raw 1002)** – posílají se na
  **subnet-broadcast** adresu odvozenou z IP modulu (např. `192.168.1.55` →
  `192.168.1.255`) s prefixem MAC daného modulu. Reaguje jen modul se
  správnou MAC, takže **funguje i po změně IP přes DHCP** (stabilní identitou
  je MAC; IP slouží jen k odvození /24 broadcastu).
- **Info (1001)** – posílá se **unicast** na poslední známou IP modulu (port
  1001 ignoruje MAC filtr, takže unicast zajistí odpověď jen od jednoho).
  Hromadné „All devices → Info" pošle jeden dotaz na každý unikátní
  subnet-broadcast. Odpovědi se sbírají na portu **2001** a aktualizují živé
  údaje v řádcích.

### Argumenty příkazové řádky

| Argument | Výchozí | Popis |
|---|---|---|
| `--devices CESTA` | `./tools/devices.json`, jinak `./devices.json` | Cesta k souboru inventury z `discover_devices.py`. |
| `--host ADRESA` | `127.0.0.1` | Rozhraní serveru. `0.0.0.0` = přístup z jiných PC. |
| `--port ČÍSLO` | `8081` | TCP port webového rozhraní. |
| `--no-browser` | vypnuto | Neotvírat automaticky prohlížeč. |

### Konfigurační soubory

- **Vstup:** `devices.json` (formát z `discover_devices.py`). Změní-li se soubor
  (např. po dalším skenu), klikněte v rozhraní na **Reload devices.json** –
  panel se načte znovu bez restartu serveru.
- Skript do `devices.json` **nezapisuje** a nemá vlastní konfigurační soubor.
- Cíle (IP, MAC, broadcast) se odvozují automaticky z inventury, nezadávají se
  ručně.

### Typický pracovní postup

```sh
# 1) Nejdřív zjisti zařízení do devices.json (viz kap. 1)
py -3 discover_devices.py

# 2) Spusť panel nad touto inventurou (otevře http://127.0.0.1:8081/)
py -3 test_discovered_web.py
```

### Příklady

```sh
# 1) Běžné spuštění: načte ./tools/devices.json, server na :8081, otevře prohlížeč
py -3 test_discovered_web.py

# 2) Vlastní inventura a port (např. soubor z continuous skenu)
py -3 test_discovered_web.py --devices config\devices.json --port 9000

# 3) Zpřístupnění z jiného PC v síti (obsluha na místě z notebooku/tabletu)
py -3 test_discovered_web.py --host 0.0.0.0
```

> **Mapovací tip:** pro velké instalace je rychlejší procházet řádky shora dolů
> a u každého kliknout Trail; jakmile víte, který pásek se rozsvítil, poznačte
> si pořadí. Při souběhu s `discover_devices.py` (port 2001) je vhodné jeden z
> nich ukončit, aby nedošlo ke kolizi na odpovědním portu.

---

## Rychlá volba nástroje

| Potřebuji… | Nástroj |
|---|---|
| zjistit, které moduly jsou online (MAC, IP, stav) | `discover_devices.py` |
| rychle poslat jeden povel / skriptovat / fuzz testovat | `test_client.py` |
| klikací obsluhu, hromadné rozeslání více modulům, hex log | `test_client_web.py` |
| **zmapovat fyzické rozložení / přiřadit indexy segmentů** | **`test_discovered_web.py`** |
