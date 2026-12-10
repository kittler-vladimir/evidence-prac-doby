# Evidence pracovní doby — Django projekt

## Technologie
- **Django 5.2 LTS** + PostgreSQL (lze spustit i proti SQLite pro lokální vývoj bez PostgreSQL serveru)
- **Celery** + Redis (připravené pro noční úlohy; v produkci neběží — tam noční úlohy spouští cron, viz [Provoz](#provoz))
- **Bootstrap 5** (server-rendered šablony)
- **openpyxl** (export do Excelu) — `weasyprint` je v `requirements.txt`, ale zatím ho nepoužívá žádný kód (žádný PDF export zatím neexistuje)

## Struktura projektu

```
config/             # settings, urls, celery
accounts/           # uživatelé, zaměstnanci, org. struktura, úvazky, svátky
timetracking/       # docházka (příchod/odchod, pohyby během směny, souhrny)
leaves/             # dovolená a další stavy, schvalování, zůstatky
reports/             # přehledy, export XLSX
templates/           # HTML šablony
```

## Instalace

```bash
# 1. Klonování a virtualenv
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# 2. Závislosti
pip install -r requirements.txt

# 3. Prostředí
cp .env.example .env
# Vyplňte .env (DB, e-mail, Redis).
# Pro lokální vývoj bez PostgreSQL serveru nastavte DB_ENGINE=sqlite
# — poběží proti souboru db.sqlite3 v kořeni projektu.

# 4. Migrace
python manage.py migrate

# 5. Superuživatel (admin)
python manage.py createsuperuser

# 6. Vygenerovat státní svátky ČR
python manage.py generuj_svatky 2025
python manage.py generuj_svatky 2026

# 7. Spustit server
python manage.py runserver
```

Ve vývoji server běží na portu **8010** (viz `.claude/launch.json`), ne na výchozím 8000.

Produkční server, nasazení nové verze a běžnou údržbu popisuje sekce
[Provoz](#provoz) níže, podrobnosti serveru [DEPLOY.md](DEPLOY.md).

### Ruční spuštění pro testery v síti

Výchozí `runserver` poslouchá jen na `localhost`, takže se na něj z jiného počítače nikdo nedostane. Pro testování s dalšími lidmi:

1. V `.env` povolte přístup přes jakoukoli adresu:
   ```
   ALLOWED_HOSTS=*
   ```
2. Spusťte server na všech rozhraních:
   ```bash
   python manage.py runserver 0.0.0.0:8010
   ```
3. Zjistěte IP adresu počítače (`ipconfig` → „IPv4 Address“) a pošlete testerům adresu ve tvaru `http://<IP>:8010/`.
4. Ověřte, že se z jiného počítače otevře přihlašovací stránka `/prihlaseni/`. Když ne:
   - **firemní proxy** — tester si v prohlížeči přidá IP adresu serveru do výjimek proxy (požadavek přes proxy vrátí 403),
   - **Windows Firewall** — povolte příchozí spojení na port 8010 (nebo pro `python.exe`).

Server běží jen, dokud je otevřený terminál a počítač nespí. Testeři pracují nad stejnou databází (`db.sqlite3`) jako vy a s `DEBUG=True` vidí při chybě detailní výpis — po testování server zastavte (Ctrl+C) a v `.env` vraťte `ALLOWED_HOSTS=localhost,127.0.0.1`.

### Testy

```bash
python manage.py test        # celá sada (accounts, timetracking, leaves, reports)
```

GitHub Actions (`.github/workflows/tests.yml`) pouští stejnou sadu na Pythonu 3.10 i 3.13
u každého PR a každého pushe do `main` (proti SQLite, bez tajných hodnot).

## Provoz

Produkce běží na http://app.dochazka.mv.cz:8010/ (Debian 13, nginx → gunicorn →
PostgreSQL 18 na `db-main-ctx.mv.cz`). Podrobné rozložení serveru, první instalace,
zálohy, obnova a rollback jsou v [DEPLOY.md](DEPLOY.md); tady je to, co je potřeba
znát pro běžný provoz.

### Nasazení nové verze

`./deploy.sh` (Git Bash na vývojovém počítači) nasadí `origin/main`: odmítne
neuložené změny i rozdíl mezi místním a vzdáleným `main`, před nasazením zazálohuje
databázi (`pg_dump`), spustí migrace, `collectstatic`, `check --deploy` (4 varování
k HTTPS jsou očekávaná — web zatím běží jen přes HTTP), přenačte gunicorn a ověří
HTTP 200. `./deploy.sh --check` jen ukáže, co by se nasadilo, nic nemění.

### Plánované úlohy na serveru (cron)

Celery worker/beat na serveru neběží — noční úlohy spouští cron
(`/etc/cron.d/evidence-prac-doby`, logy v `/var/log/evidence-prac-doby/`):

| Kdy | Úloha |
|-----|-------|
| denně 2:00 | `close_open_sessions` — zapomenuté odchody a pohyby označí k opravě (viz níže) |
| denně 2:30 | záloha databáze `pg_dump` do `/srv/evidence-prac-doby/backups/`, uchovává se 14 dní |
| 1. ledna 3:00 | `obnov_rocni_naroky` — založí zůstatky dovolené a indispozičního volna na nový rok |

`close_open_sessions` záznamy jen označí (`[AUTOMATICKY]`) k ruční opravě —
zaměstnanec je opraví sám z hlavní stránky nebo Výkazu, vedoucí v přehledu Odbor.
Jedinou výjimkou je pevná pracovní doba: zapomenutý pohyb typu se zaškrtnutým
„Ukončit na konci pracovního bloku“ (výchozí služební cesta a lékař) ukončí na konci
posledního časového bloku úvazku pro daný den v týdnu, a spolu s ním i pracovní blok.

`obnov_rocni_naroky` je idempotentní (opakované spuštění nic nezdvojí). Bere rok
z UTC času, proto nesmí běžet 1. ledna před 1:00 místního času.

### Roční údržba (do konce prosince)

- **Svátky na další rok** se negenerují automaticky. Bez nich se svátek počítá jako
  pracovní den (žádosti o dovolenou by odečetly hodiny i za svátek). Na serveru:
  ```bash
  cd /srv/evidence-prac-doby/app && sudo -u evidence ../venv/bin/python manage.py generuj_svatky <rok>
  ```
- **Nároky** (`Nárok na dovolenou`, `Nárok na indispoziční volno` v adminu): pokud se
  nárok od nového roku mění, přidat nový řádek s „platné od“ 1. 1. ještě před během
  `obnov_rocni_naroky`. Už založené zůstatky se změnou nároku zpětně nepřepočítají.
- **Po 1. lednu** zkontrolovat log `obnov_rocni_naroky.log` (varování ⚠ znamená typ,
  u kterého nebylo jasné, jaký nárok založit).

### E-maily

Notifikace (nová žádost → schvalovateli, schválení/zamítnutí → žadateli, zrušení,
zkrácení žádosti) se odesílají přes nastavení `EMAIL_*` v `.env`. V produkci je zatím
nastavený `console` backend (testovací fáze) — e-maily se nikomu neposílají, jen se
zapíší do logu gunicornu. Před ostrým provozem přepnout na SMTP (viz DEPLOY.md).
Chyba odeslání nikdy nezablokuje uložení žádosti.

### Verze a přehled změn

Verze aplikace je v souboru `VERSION` (`MAJOR.MINOR.PATCH`), zobrazuje se v patičce
každé stránky a odkazuje na přehled změn `/zmeny/`, který vykresluje `CHANGELOG.md`.
Každá změna viditelná pro uživatele zvedne verzi ve stejném PR (nová funkce MINOR,
oprava PATCH) a přidá řádek do `CHANGELOG.md` pod datum sloučení. Interní změny
(refaktoring, testy, dokumentace) verzi nemění. Verze se nikdy needituje na serveru —
přichází s kódem přes `deploy.sh`.

## Celery (vývoj)

```bash
# V samostatných terminálech
celery -A config worker -l info
celery -A config beat -l info
```

Jako Celery úloha je připravený jen `close_open_sessions` (`PeriodicTask`
`timetracking.tasks.close_open_sessions`, každou noc ve 2:00 Europe/Prague,
zaregistrovaný migrací `timetracking/migrations/0006_schedule_close_open_sessions.py`).
Začne fungovat sám, jakmile poběží worker i beat. `obnov_rocni_naroky` Celery úlohu
nemá — spouští se ručně nebo cronem. Kdyby se Celery někdy nasadilo vedle cronu,
jeden z plánovačů vypněte (dvojí běh nic nezdvojí, ale je zbytečný).

### Ruční spuštění `close_open_sessions`

Bez čekání na noční běh (nebo bez rozeběhnutého Celery workeru/beatu vůbec) jde spustit přímo:

```bash
# přes management command (výchozí práh 14 hodin)
python manage.py close_open_sessions
python manage.py close_open_sessions --hodiny 12   # jiný práh

# nebo přes Celery task obal (stejný efekt)
python manage.py shell -c "from timetracking.tasks import close_open_sessions; close_open_sessions()"
```

> Na Windows může výstup s diakritikou vypadat rozbitě (`stdout` bere kódování z konzolové codepage, ne UTF-8) — pomůže `export PYTHONIOENCODING=utf-8` (Git Bash) před spuštěním.

## Organizační hierarchie

```
Sekce → Odbor → Oddělení → Zaměstnanec
```

Schvalovací řetěz kopíruje tuto hierarchii: zaměstnanec → vedoucí oddělení →
vedoucí odboru → ředitel sekce → admin (pokud vedoucí není na žádné úrovni
nastaven). Vypočítává `Employee.get_schvalovatel()`.

## Docházka a pohyby

- `WorkSession` — jeden blok příchod/odchod. Uvnitř probíhajícího bloku lze
  evidovat `Pohyb` (oběd, lékař, soukromá záležitost...) podle číselníku
  `TypPohybu`, který zvlášť pro pevnou a pro pružnou pracovní dobu určuje, zda
  se doba pohybu započítává do odpracované doby (u pružné doby i „jen v jádrové
  době“), a zda zaměstnanec zůstává veden jako přítomný na pracovišti.
  Nastavuje se v administraci u každého typu pohybu (sloupce „započítání u pevné
  / pružné pracovní doby“).
- U **pevné pracovní doby** (`TypUvazku.druh_pracovni_doby = PEVNA`) se
  odpracovaná doba počítá jen v rámci časových bloků (`CasovyBlokUvazku`)
  zaškrtnutých pro daný den v týdnu — čas mimo blok se nezapočítá vůbec
  (ani jako práce, ani jako přesčas/nedostatek); pohyby se u ní neodečítají, pokud
  typ pohybu nemá u pevné doby nastaveno „nezapočítává se“ (pak se odečte část
  uvnitř bloku).
  Den bez zaškrtnutého bloku dá 0 odpracovaných minut.
- Měsíční přehledy (Výkaz, Odbor) a export do Excelu zobrazují aktuální měsíc;
  šipkami nebo výběrem měsíce a roku lze přejít na dřívější měsíc (od prvních
  záznamů po aktuální měsíc, budoucí měsíce se nenabízejí).
- `WorkdaySummary` je odvozený denní souhrn — nikdy se nezapisuje přímo,
  přepočítá se signálem po každé změně `WorkSession`/`Pohyb`. Změna časových bloků
  úvazku nebo logiky výpočtu už uložené souhrny **nepřepočítá** — pro dotčené dny je
  potřeba ručně zavolat `WorkdaySummary.prepocitej(zamestnanec, datum)`.
- **Zapomenutý odchod nebo návrat z pohybu** (otevřený záznam z dřívějšího dne) se
  ukáže jako upozornění „Opravit záznam“ na hlavní stránce a ve Výkazu; vedoucí ho
  vidí v přehledu Odbor („Záznamy k opravě v týmu“) a může ho opravit za zaměstnance
  ze svého rozsahu správy.
- **Denní přehled přítomnosti** určuje stav zaměstnance v tomto pořadí: schválený
  stav typu přítomnosti (např. home office) > dnes probíhající pohyb typu, který se
  „nezobrazuje na pracovišti“ (zobrazí se název pohybu, např. „Lékař“) > Přítomen
  (otevřený blok docházky) > schválená nepřítomnost > Nepřítomen.

## Stavy a dovolená

- `TypStavu` je obecný číselník stavů zaměstnance (dovolená, nemoc,
  indispoziční volno, služební volno, OČR, home office...).
- Typy s `vyzaduje_schvaleni=True` (dovolená, indispoziční volno) jdou přes
  žádost `ZadostOStav` a schvalovací workflow (e-mail žadateli i schvalovateli).
  Kdo sám schvaluje žádosti (vedoucí, zástupce), si ve výjimečném případě může
  vlastní čekající žádost schválit sám tlačítkem „Schválit sám“ v detailu —
  povinný důvod se uloží k žádosti, ta je označená „Schváleno vlastní osobou“
  a nadřízenému zmizí z „Ke schválení“ (bez e-mailu).
- Typy s `vyzaduje_schvaleni=False` (nemoc, OČR, služební volno, home office)
  si zaměstnanec zapisuje sám, rovnou schválené, bez e-mailu.
- Dovolenou lze zadat i **po hodinách** (čas od–do), pokud to typ stavu povoluje
  (`umoznuje_zadani_po_hodinach` v administraci; ve výchozím stavu jen dovolená).
  U pružné doby jen v rámci jednoho dne, u pevné i přes více dnů jako souvislý
  interval podle pracovních bloků. Hodiny se odečtou ze zůstatku a schválená
  hodinová dovolená se započítá do denní normy ve Výkazu.
- Roční nároky (`NarokDovolene`, `NarokIndispozicnihoVolna`) jsou společné pro
  všechny; zůstatky (`ZustatekStavu`) se do nového roku převádí příkazem
  `obnov_rocni_naroky` (dovolená = nevyčerpaný zbytek + roční nárok, indispoziční
  volno = jen nový nárok, zbytek propadá). Nový zaměstnanec dostane zůstatky na
  aktuální rok hned při založení.
- Žádosti o stav se **nesmí překrývat** (ani po hodinách). Výjimkou jsou typy
  s „Má přednost“ (nemoc, OČR): jejich zápis automaticky zkrátí nebo zruší
  překrývající se žádost jiného typu a zaměstnanci i schvalovateli přijde e-mail.
- **Zrušení schválené nepřítomnosti** (i zpětně, celé nebo jen zbývajících dnů):
  u typů se schvalováním jde jako žádost o zrušení ke schvalovateli, ostatní se
  zruší hned; vyčerpané hodiny se vrátí do zůstatku. Při příchodu v den schválené
  nepřítomnosti aplikace upozorní a nabídne její zrušení (příchod nikdy neblokuje).

## Klíčové byznys pravidla

| Pravidlo | Hodnota |
|----------|---------|
| Povinná přestávka po | 6 hodinách práce |
| Délka přestávky | 30 minut (neplatí do odpracované doby) |
| Přesčas / nedostatek | `prescos_minuty` je podepsaná bilance (odpracováno − denní norma; u pružné doby `hodiny_denne`, u pevné čistá doba bloků daného dne, takže odpracovaný celý blok je vždy nula); kladné dny se zobrazují jako přesčas, záporné jako nedostatek — vždy zvlášť, nikdy neseskládané do jednoho čísla |
| Dovolená a další stavy | evidovány v hodinách: pracovní dny × denní norma úvazku — u pružné doby `hodiny_denne` (8 h), u pevné čistá doba bloků daného dne (po–čt 8 h 15 min, pá 7 h) |
| Státní svátky | generovány z knihovny `holidays`, admin může upravit |

## Administrace

- Django admin (`/admin/`) — správa org. struktury, svátků, úvazků, číselníků;
  zaměstnance lze vytvořit i smazat přímo z formuláře uživatele. Pro `is_staff`
  uživatele je odkaz i v horní liště (dropdown se jménem).
- Vlastní web UI (namespace `accounts`, `timetracking`, `leaves`, `reports`,
  namontováno v `config/urls.py`) — zaměstnanci, docházka, žádosti, přehledy.

### Nastavení, která mění chování aplikace

- **Typy stavu** — „Kategorie pro přehled přítomnosti“ s hodnotou *Dovolená* nebo
  *Indispoziční volno* určuje, že se nárok typu bere z globálního nastavení
  a každý rok obnovuje (jiné místo pro to není). Dále „Vyžaduje schválení“
  (schvalovací workflow vs. vlastní zápis), „Odečítá ze zůstatku“ (jen u typů se
  schválením), „Je přítomnost“ (home office), „Umožňuje zadání po hodinách“
  a „Má přednost“ (jen typy bez schválení — nemoc, OČR).
- **Typy pohybu** — započítání do odpracované doby zvlášť pro pevnou a pružnou
  pracovní dobu, „Zobrazuje se na pracovišti“ (nezaškrtnuto = v přehledu
  přítomnosti se po dobu pohybu místo „Přítomen“ ukáže název pohybu) a „Ukončit na
  konci pracovního bloku“ (noční automatické ukončení u pevné doby).
- **Typy úvazku** — u pevné pracovní doby musí mít každý časový blok zaškrtnuté dny
  v týdnu; blok bez zaškrtnutého dne se nezapočítá nikde (ani norma, ani práce).
- **Funkce** — číselník rolí (vedoucí oddělení, ředitel odboru, sekretariát odboru,
  ředitel sekce, zaměstnanec) s oprávněními ke správě zaměstnanců; nové role lze
  přidat bez zásahu do kódu. Kódy pěti základních rolí nejdou přejmenovat ani
  smazat. Vedoucího je potřeba nastavovat přes funkci zaměstnance — pole „vedoucí“
  u Sekce/Odboru/Oddělení zapsané přímo v adminu funkci zaměstnanci nedoplní, takže
  takový vedoucí nemá přístup ke správě svých lidí.
- **Zástupce** si držitel vedoucí funkce vybírá sám (stránka „Můj zástupce“);
  zástupce má stejná práva a v nepřítomnosti vedoucího přebírá schvalování nových
  žádostí.

## TODO (rozšíření)

- [ ] Kalendářní zobrazení dovolené týmu
- [ ] Nastavení hesla při prvním přihlášení (e-mail s tokenem)
- [ ] 2FA pro přihlášení
- [ ] API pro terminálové docházkové čtečky (DRF)
- [ ] Upozornění/validace příchodu a odchodu proti časovým blokům úvazku — dnes bloky jen ovlivňují *výpočet* odpracované doby (ořezání u pevné pracovní doby, odečítání pohybů mimo jádro u pružné), příchod/odchod mimo blok systém nijak neomezí ani na něj neupozorní
- [ ] Hlídač změny kategorie typu stavu — změna „Kategorie pro přehled přítomnosti“ z/na *Dovolená* nebo *Indispoziční volno* u typu, který už má zůstatky nebo žádosti, dnes tiše změní chování nároků (globální nárok, roční obnova, kontrola nároku u nových žádostí); admin by měl dostat varování nebo potvrzení
- [ ] E-maily na produkci — přepnout `EMAIL_BACKEND` z `console` (e-maily jdou jen do logu gunicornu) na SMTP a nastavit skutečný `DEFAULT_FROM_EMAIL` před ostrým provozem (viz DEPLOY.md)
