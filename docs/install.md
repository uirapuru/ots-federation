# Instalacja ots-federation

Wtyczka dodaje do OpenTAKServer 1.8.3 federację z innymi serwerami. Demon federacji
działa w osobnym venv, bo ma własne zależności (grpcio, protobuf, lxml i inne).
Wtyczka nie dokłada nic do zależności OTS.

Budowa wydania: `scripts/build.sh` tworzy w `dist/` jedno koło `ots_federation-<wersja>-py3-none-any.whl`
(wtyczka i demon razem), katalogi `wheelhouse-amd64/` i `wheelhouse-arm64/` z zależnościami demona
(Python 3.12 i 3.13, manylinux) oraz, z `--images`, obrazy Dockera. Python 3.11 (Pi OS bookworm)
nie jest wspierany: pakiet wymaga 3.12 lub nowszego.

## Instalacja bez internetu (Raspberry Pi, serwer w terenie)

Skopiuj na serwer koło i właściwy katalog `wheelhouse-<arch>` (`amd64` albo `arm64`).
`<OTS_DATA_FOLDER>` to katalog danych OTS (w obrazie: `/app/ots`).

    python3 -m venv <OTS_DATA_FOLDER>/federation/venv
    <OTS_DATA_FOLDER>/federation/venv/bin/pip install --no-index \
        --find-links wheelhouse-<arch> "ots-federation[daemon]"

Wtyczkę zainstaluj w venv samego OTS, koniecznie bez zależności:

    <venv OTS>/bin/pip install --no-deps wheelhouse-<arch>/ots_federation-*.whl

Wtyczka domyślnie szuka demona w `<OTS_DATA_FOLDER>/federation/venv/bin/python`.
Inną ścieżkę wskaż zmienną `OTS_FEDERATION_DAEMON_PYTHON`. Po instalacji zrestartuj OTS.
Demon może używać innego Pythona niż OTS (3.12 albo 3.13).

## Ustawienia serwera po instalacji

Wtyczka działa od razu po instalacji, bez wizyty na ekranie. Przy pierwszym starcie OTS:

1. Ustawia nazwę serwera z `OTS_FQDN`. Ta nazwa trafia do certyfikatów: do SAN jako nazwa DNS,
   a gdy `OTS_FQDN` jest adresem IPv4, jako adres IP.
2. Zakłada CA federacji. Dane dla partnera (CA, nazwa serwera, port) można pobrać od razu.
3. Włącza rolę serwera na porcie 9001 i wydaje certyfikat serwera.
4. Ustawia hub, jeśli podasz go w zmiennych wdrożenia. Bez tych zmiennych hub zostaje pusty.

Wtyczka czyta `OTS_FQDN` z konfiguracji OTS, a gdy jej tam nie ma, ze zmiennej środowiskowej
procesu OTS. OTS 1.8.3 i 1.8.4 nie przenoszą tej zmiennej do konfiguracji, więc w kontenerze
liczy się zmienna środowiskowa usługi `ots`. Wartość `_` znaczy „brak nazwy”. Kropka na końcu
nazwy (`ots.example.org.`) jest usuwana. Adres IPv6 nie może być nazwą serwera: wtyczka go pomija
i pokazuje ostrzeżenie. Użyj wtedy nazwy DNS.

Bez `OTS_FQDN` (i bez `OTS_FEDERATION_SERVER_NAME`) wtyczka startuje bez nazwy serwera. Rola
serwera jest wtedy włączona, ale nie słucha. Ekran pokazuje to w karcie „Rola serwera”. Rola
rusza, gdy ustawisz nazwę serwera na ekranie.

Rola serwera włączona domyślnie znaczy, że każda instalacja słucha na porcie 9001. Port jest
otwarty dla każdego, kto do niego dotrze, ale demon przyjmuje tylko partnera z certyfikatem
podpisanym przez CA przypięte w federacji przychodzącej. Bez takiej federacji odrzuca każde
połączenie. Jeśli nie potrzebujesz połączeń przychodzących, ustaw `OTS_FEDERATION_SERVER_ROLE=off`
i nie publikuj portu.

### Trzy warstwy ustawień

Nazwa serwera, hub i rola serwera mają po trzy źródła. Wyższa warstwa wygrywa:

1. wartości domyślne wtyczki: nazwa z `OTS_FQDN`, rola serwera włączona na porcie 9001, brak huba,
2. zmienne wdrożenia (tabela niżej),
3. zmiany zapisane na ekranie wtyczki albo przez token API.

Ekran przy każdym ustawieniu pokazuje jego źródło. `GET /state` zwraca je w polu `sources`
(`default`, `environment`, `saved`), a w `saved_settings` listę ustawień zapisanych na ekranie.
Błędna wartość zmiennej nie zatrzymuje wtyczki: wtyczka ją pomija, zapisuje w dzienniku
i pokazuje na ekranie (`settings_problems` w `GET /state`). Zmienne wtyczka czyta przy starcie OTS.

| Zmienna | Znaczenie |
|---|---|
| `OTS_FEDERATION_SERVER_NAME` | Nazwa serwera. Zastępuje `OTS_FQDN`. |
| `OTS_FEDERATION_SERVER_ROLE` | `on` albo `off` (także `true`/`false`, `1`/`0`, `yes`/`no`). Domyślnie `on`. |
| `OTS_FEDERATION_SERVER_PORT` | Port roli serwera, który wtyczka podaje partnerowi. Domyślnie 9001. |
| `OTS_FEDERATION_HUB_ADDRESS` | Adres huba, `host:port`. |
| `OTS_FEDERATION_HUB_SERVER_NAME` | Nazwa TLS huba. Domyślnie nazwa hosta z adresu huba. |
| `OTS_FEDERATION_HUB_CA_FILE` | Ścieżka do pliku PEM z CA huba (w kontenerze `ots`), najwyżej 64 KiB. |
| `OTS_FEDERATION_HUB_CA_PEM` | CA huba wpisane wprost, zamiast pliku. Tylko poza Compose: fragment Compose tej zmiennej nie przekazuje. Ustaw jedną z dwóch zmiennych CA. |

Hub ze zmiennych wymaga adresu i CA. CA huba to jeden albo kilka certyfikatów CA w PEM. Każdy blok
musi być poprawnym certyfikatem CA, inaczej wtyczka odrzuca całe CA. Gdy CA huba jest też CA partnera federacji bezpośredniej,
wtyczka nie używa tego huba i pokazuje ostrzeżenie. Na ekranie i przez API taki hub dostaje
odmowę `409 hub_ca_taken`.

`OTS_FEDERATION_HUB_ADDRESS`, `OTS_FEDERATION_HUB_SERVER_NAME` i `OTS_FEDERATION_SERVER_PORT`
czyta też usługa `federation-daemon` w trybie `external`. Znaczą tam to samo, więc jeden plik `.env`
ustawia wtyczkę i demona.

Gdy na ekranie zmienisz tylko adres albo nazwę TLS huba i zostawisz pole CA puste, wtyczka zapisze
na ekranie CA wzięte ze zmiennej. Od tej chwili zmiana pliku z `OTS_FEDERATION_HUB_CA_FILE` nie
działa, dopóki nie przywrócisz ustawień domyślnych.

Gdy zmienne wdrożenia łamią reguły federacji, wtyczka nic nie blokuje, ale pokazuje ostrzeżenie.
Dotyczy to dwóch przypadków: rola serwera wyłączona przy federacjach przychodzących oraz brak nazwy
serwera przy hubie albo federacjach. Zmiana portu roli serwera nie daje ostrzeżenia: podaj nowy
port partnerom federacji przychodzących.

### Przywracanie ustawień domyślnych

Przycisk „Przywróć ustawienia domyślne” w zakładce „Serwer i hub” usuwa nazwę serwera, hub i rolę
serwera zapisane na ekranie. Wtyczka wraca wtedy do zmiennych wdrożenia i wartości domyślnych.
To samo robi `POST /api/plugins/ots-federation/restore-defaults` (sesja administratora z tokenem
CSRF albo token API).

Przywrócenie nie usuwa federacji, CA federacji ani certyfikatów. Wtyczka odmawia, gdy po
przywróceniu:

- rola serwera byłaby wyłączona, a istnieją federacje przychodzące (`409 inbound_federations_exist`),
- serwer nie miałby nazwy, a istnieje hub albo federacja (`409 restore_needs_server_name`).

Gdy zmienia się nazwa serwera, hub albo port roli serwera, wtyczka uruchamia demona ponownie.
Partnerzy znają nas po nazwie serwera. Okno potwierdzenia podaje nową nazwę, gdy przywrócenie ją
zmienia, a federacje istnieją.

### Aktualizacja z wersji 0.2

Wersja 0.3 zapisuje `state.json` w nowym formacie (wersja 2). Nazwa serwera, hub i rola serwera
z wersji 0.2 stają się ustawieniami zapisanymi na ekranie i działają jak dotąd. Rola serwera
wyłączona w 0.2 zostaje wyłączona. Nową rolę domyślną (włączoną) dostaniesz po przywróceniu
ustawień domyślnych. Przed pierwszym zapisem w nowym formacie wtyczka kopiuje stary plik do
`state.v1.json` (raz, uprawnienia 0600). Wersja 0.2 nie czyta nowego formatu: przed powrotem do 0.2
zastąp `state.json` plikiem `state.v1.json`.

## Docker

    scripts/build.sh --images

Powstają obrazy `ots-federation/ots:<wersja>` (oficjalny OTS 1.8.3 z wtyczką w `/app/venv`
i demonem w `/app/federation-venv`, ustawione `OTS_FEDERATION_DAEMON_PYTHON`) oraz
`ots-federation/daemon:<wersja>` (sam demon, tryb `external`). Inny obraz bazowy:
`scripts/build.sh --ots-image <obraz>`.

Fragmenty z `deploy/compose/` dokładasz do oficjalnego `compose.yaml`:

    docker compose -f compose.yaml -f deploy/compose/compose.federation.yaml \
        -f deploy/compose/compose.federation.server.yaml up -d

`compose.federation.server.yaml` publikuje port roli serwera. Pomiń go, gdy wyłączasz rolę serwera
(zob. „Ustawienia serwera po instalacji”).

### CoT SSL i wspólny katalog CA

W oficjalnym Compose gniazdo CoT SSL obsługuje osobny kontener `eud_handler_ssl`, nie proces `ots`.
Dlatego:

- `OTS_FEDERATION_COT_HOST` musi wskazywać nazwę tej usługi w sieci Compose (w fragmencie `eud_ssl`;
  sprawdź nazwę w swoim `compose.yaml`). Bez tego demon łączy się z `127.0.0.1` i nikt tam nie słucha.
- Marti i API są w kontenerze `ots`: `OTS_FEDERATION_MARTI_HOST` i `OTS_FEDERATION_API_HOST`
  zostają domyślne (`127.0.0.1`) w trybie `subprocess`.
- `/app/ots` musi pochodzić z zamontowanego wolumenu lub katalogu (nie z warstwy obrazu), inaczej dane znikną z kontenerem.
- Wolumen z `/app/ots` musi być wspólny dla `ots` i `eud_ssl`. Leży w nim CA serwera
  oraz katalog `federation/`. Wtyczka nie zakłada nowego CA po cichu, gdy federacje istnieją
  a pliku CA brakuje.
- Wszystkie kontenery OTS (`ots`, `ots-cot-parser`, `eud_ssl`, `eud_tcp`) używają tego samego obrazu z wtyczką.

### Tryb external

Demon w osobnym kontenerze (`--profile external`). Wtyczka nie uruchamia wtedy procesu,
a diagnostykę i metryki czyta z usługi `federation-daemon`. Ustaw w `.env`:

    OTS_FEDERATION_DAEMON_MODE=external
    OTS_FEDERATION_DIAG_URL=http://federation-daemon:9110
    OTS_FEDERATION_METRICS_URL=http://federation-daemon:9109/metrics

Demon wystawia diagnostykę i metryki pod adresem z `FED_DIAG_HOST`. Domyślnie to `127.0.0.1`,
czyli tylko wewnątrz kontenera. Fragment Compose ustawia w usłudze `federation-daemon`
`FED_DIAG_HOST=0.0.0.0`, żeby kontener `ots` mógł je czytać. Portów 9109 i 9110 nie wystawiaj
poza sieć Compose: diagnostyka nie ma logowania.

W trybie `subprocess` zmienne `FED_*` ustawia wtyczka. W trybie `external` fragment Compose ustawia
je sam, a Ty podajesz w `.env`:

- `OTS_FEDERATION_SERVER_NAME`: nazwa serwera. Tryb `external` nie działa bez konfiguracji: demon
  nie bierze nazwy z `OTS_FQDN`, więc tę zmienną musisz ustawić. Starsza nazwa `OTS_FEDERATION_ENV_NAME`
  nadal działa i ma pierwszeństwo dla demona. Wtyczka jej nie czyta: jeśli różni się od
  `OTS_FEDERATION_SERVER_NAME`, wtyczka i demon używają różnych nazw. Usuń ją z `.env`,
- `OTS_FEDERATION_HUB_ADDRESS`, `OTS_FEDERATION_HUB_SERVER_NAME`: adres huba i jego nazwa TLS. Potrzebne tylko
  wtedy, gdy federujesz przez hub. Przy samych połączeniach bezpośrednich zostaw je puste.
  Wtyczka czyta te same zmienne. Nie zmieniaj huba na ekranie: demon w trybie `external` nie czyta go z wtyczki.
  Gdy wtyczka odrzuci hub, bo jego CA jest CA partnera, demon nadal dostaje `FED_HUB_ADDRESS`, ale nie
  łączy się z hubem, bo wtyczka nie zapisała pliku CA huba,
- `OTS_RABBITMQ_USERNAME`, `OTS_RABBITMQ_PASSWORD` (oraz `OTS_RABBITMQ_SERVER_ADDRESS`, domyślnie `rabbitmq`): dostęp do RabbitMQ,
- `OTS_FEDERATION_COT_HOST`: ta sama nazwa usługi CoT SSL co dla wtyczki,
- `OTS_FEDERATION_DATA`: nazwa wolumenu (albo ścieżka katalogu) zamontowanego jako `/app/ots` w oficjalnym `compose.yaml`; musi się zgadzać, inaczej demon nie zobaczy CA ani plików federacji.

Hasło konta technicznego `fed_daemon` demon czyta z pliku `FED_OTS_ADMIN_PASSWORD_FILE`
(`/app/ots/federation/daemon-admin.secret`), który zakłada wtyczka. Brak lub pusty plik:
demon czeka bezczynnie i co 5 s czyta ustawienia od nowa; gdy wtyczka utworzy plik, demon startuje sam. Obraz demona działa jako uid 1000, gid 1024, jak użytkownik `ots` w obrazie OTS.

## Rola serwera i połączenia bezpośrednie

Połączenie bezpośrednie łączy nasz serwer z serwerem partnera bez huba. Są dwa kierunki:

- wychodzące: nasz demon łączy się z adresem partnera,
- przychodzące: partner łączy się z naszym serwerem federacji (rola serwera).

Rola serwera jest domyślnie włączona (zob. „Ustawienia serwera po instalacji”). Na ekranie wtyczki
zmieniasz ją w zakładce „Serwer i hub”, polem „Przyjmuj połączenia od partnerów”. Wtyczka zakłada certyfikat serwera
(`server.crt`, `server.key`) z nazwą serwera w SAN i zapisuje port. Demon startuje serwer gRPC
tylko wtedy, gdy oba pliki istnieją. Wyłączenie roli usuwa oba pliki. W trybie `subprocess` wtyczka
uruchamia wtedy demona ponownie i serwer się zamyka. W trybie `external` serwer dalej słucha na porcie,
ale odrzuca każde połączenie, bo nie ma już żadnego partnera. Port zamknie się dopiero po restarcie
kontenera demona.

### Port roli serwera

Port musi być dostępny dla partnera. Domyślnie 9001.

- Tryb `subprocess`: demon działa w kontenerze `ots`, więc ten kontener musi publikować port.
  Robi to fragment `compose.federation.server.yaml`. Numer portu bierze z `OTS_FEDERATION_SERVER_PORT`
  (domyślnie 9001), tak samo jak wtyczka. Jeśli zmienisz port na ekranie wtyczki, ustaw ten sam
  numer w `OTS_FEDERATION_SERVER_PORT`. Adres nasłuchu zmienia `OTS_FEDERATION_SERVER_BIND`
  (domyślnie `0.0.0.0`).
- Tryb `external`: port publikuje kontener `federation-daemon`. Fragment Compose ustawia w nim
  `FED_SERVER_PORT=9001` i `FED_SERVER_BIND` z `OTS_FEDERATION_SERVER_BIND`. Port na hoście wybierasz
  zmienną `OTS_FEDERATION_SERVER_PORT` (domyślnie 9001). Wtyczka czyta tę samą zmienną i podaje
  partnerowi ten numer. W tym trybie przełącznik roli na ekranie wtyczki decyduje tylko o tym,
  czy istnieją pliki certyfikatu.

Otwórz ten port w zaporze serwera i w zaporze sieci (grupa zabezpieczeń). Portów 9109 i 9110 nie otwieraj.

### Dane dla partnera

Przekaż administratorowi partnera:

1. Nasze CA (przycisk „Pobierz nasze CA” na ekranie wtyczki albo `GET /api/plugins/ots-federation/export-ca`).
2. Nazwę serwera. Jest w SAN naszego certyfikatu serwera.
3. Adres i port serwera federacji (sekcja „Dane dla partnera”, API `GET /api/plugins/ots-federation/connection`).
4. Odcisk CA, żeby mógł sprawdzić, że dostał właściwy plik.

Od partnera dostajesz jego CA w formacie PEM. Jeśli certyfikaty partnera podpisał pośredni urząd
certyfikacji, wklej pakiet: certyfikat główny i wszystkie pośrednie. Samo główne CA nie wystarcza.
Wtyczka uznaje za partnera tylko tego, kto przedstawi certyfikat z wklejonego pakietu.

### Etykiety grup partnera

Pole „grupy partnera” (`partner_groups`) zawiera nazwy grup, które partner wysyła i oczekuje.
Nasze zdarzenia wychodzą z grupą federacji i z tymi etykietami. OTS 1.8.3 przyjmuje zdarzenie tylko
wtedy, gdy jedna z etykiet równa się nazwie jego grupy OUT. Wpisz więc nazwę grupy OUT partnera.

### Administrator TAK Server 5.8 po drugiej stronie

Wszystkie kroki można wykonać też w interfejsie TAK Servera (Federation, Federate Certificate
Authorities i Groups). Poniżej odpowiedniki REST, wywoływane certyfikatem administratora.

Partner łączy się do nas (TAK Server jest klientem):

1. Wgraj nasze CA: `POST /Marti/api/federatecertificates`, formularz multipart, pole `file`.
   Wgranie restartuje serwer v2 TAK Servera i zrywa wszystkie jego sesje v2.
2. Przypisz grupy dla tego CA: `POST /Marti/api/federatecagroups` z treścią
   `{"caId":"<SHA-256 CA>","group":"__ANON__","direction":"BOTH"}`. Grupy ustawione dla całego CA
   dostaje każdy przyszły federat tego CA.
3. Dodaj połączenie wychodzące: `POST /Marti/api/outgoingconnections` z treścią
   `{"displayName":"nazwa_serwera","address":"<nasz adres>","port":9001,"enabled":true,"protocolVersion":2,"reconnectInterval":15,"unlimitedRetries":true,"tls":true}`.
   Nazwa wyświetlana nie może zawierać znaku `-` (użyj `_`). Protokół musi mieć wartość 2.
4. Sprawdź stan: `GET /Marti/api/outgoingconnections` (pola `connectionStatusValue`, `lastError`).

Bez przypisanych grup połączenie działa, ale TAK Server nic nie wysyła.

Wymagania po stronie TAK Servera 5.8:

- Federacja v2 jest włączona w `CoreConfig.xml`: `<federation enableFederation="true">` i w
  `<federation-server ...>` atrybut `v2port="9001"` (`v2enabled` ma wartość domyślną `true`; konfiguracja próby miała go wpisany jawnie, a `v1enabled="false"`).
- Plik `CoreConfig.xml` jest zapisywalny dla użytkownika TAK Servera. Inaczej zmiany z REST
  (federaci, grupy, połączenia wychodzące) żyją tylko w pamięci i giną po restarcie.

Nasz serwer łączy się do TAK Servera (jest serwerem):

1. Wgraj nasze CA tym samym wywołaniem `POST /Marti/api/federatecertificates`.
2. Przypisz grupy dla CA (`federatecagroups`) albo dla federatu:
   `POST /Marti/api/federategroups` z treścią `{"federateId":"<SHA-256 naszego certyfikatu klienta>","group":"__ANON__","direction":"BOTH"}`.
   Identyfikator federata to odcisk SHA-256 naszego certyfikatu klienta (po pierwszym połączeniu widać go w `GET /Marti/api/federatedetails`).
3. Podaj nam adres, port federacji v2 (domyślnie 9001) i pakiet CA TAK Servera.
   Nazwy TLS partnera nie musisz podawać: demon odczytuje ją z certyfikatu partnera.
   Opcjonalne pole „Nazwa TLS partnera” tylko ją nadpisuje.
   TAK Server tworzy federata sam przy pierwszym połączeniu, bez zatwierdzania.

TAK Server nie sprawdza nazwy hosta naszego certyfikatu, ale wymaga naszego CA w swoim magazynie.

### Administrator OTS 1.8.3 bez wtyczki po drugiej stronie

W wbudowanej federacji OTS (`/api/federation/*`) administrator partnera robi to:

1. Zakłada grupę OTS (`POST /api/groups`) i użytkownika (np. `fedviewer`), który ją widzi, z członkostwem IN i OUT
   (`PUT /api/groups`, pole `direction`). Użytkownik potrzebuje certyfikatu (`POST /api/certificate`).
2. Wgrywa nasze CA (`POST /api/federation/certificate`, plik w polu `cert_file`).
3. Tworzy federata (`POST /api/federation/federate`) z odpowiedzi z kroku 2, z `automatic_group_mapping: true`
   i `common_name` równym nazwie serwera z naszego SAN. OTS sprawdza SAN, nie CN certyfikatu,
   więc inna wartość kończy się błędem `Hostname Verification Check failed`.
4. Zakłada połączenie (`POST /api/federation`) z adresem i portem naszego serwera, `protocol_version: "2"`
   i `auth_token_type` (pole wymagane, np. `automatic`), z `enabled: false` oraz z `federate_id` federata z kroku 3.
5. Przypisuje grupę do połączenia dla kierunków IN i OUT (`PUT /api/federation/groups`). Nazwa grupy OUT
   musi równać się jednej z naszych `partner_groups`. Bez `automatic_group_mapping` OTS nie odwzorowuje etykiet.
6. Włącza połączenie (`PATCH /api/federation`, `enabled: true`) kilka sekund po tym, jak federacja
   przychodząca pojawi się na naszym ekranie wtyczki. Nasz demon czyta konfigurację co 5 s, a OTS 1.8.3
   nie ponawia nieudanego pierwszego połączenia. Jeśli połączenie nie wstało, administrator wyłącza je
   i włącza ponownie.

Po dłuższym wyłączeniu naszego serwera `fed_daemon` OTS 1.8.3 nie łączy się sam (zob. znane ograniczenia).

## Token API (automatyzacja)

Domyślnie trasy wtyczki przyjmują tylko zalogowanego administratora OTS z tokenem CSRF ekranu.
Program, który zarządza federacjami za administratora (na przykład panel usługodawcy), może
zamiast tego używać tokenu API:

- `OTS_FEDERATION_API_TOKEN_FILE`: ścieżka do pliku z tokenem API, same znaki ASCII, co
  najmniej 32. Bez tej zmiennej token API jest wyłączony. Plik jest czytany przy każdym
  żądaniu, więc wymiana tokenu nie wymaga restartu.
- `OTS_FEDERATION_API_ACTOR_PREFIX`: przedrostek autora zmian, domyślnie `api`. Wartość `ots`
  jest zarezerwowana dla zmian z ekranu i zamienia się na `api`.

Żądanie wysyła `Authorization: Bearer <token>` i opcjonalnie `X-Federation-Actor: <login>`
(domyślnie `token`). Zmiana trafia do dziennika i pola `created_by` jako
`<przedrostek>:<login>`. Login podaje posiadacz tokenu API, wtyczka go nie sprawdza.

Token API otwiera tylko te trasy:

- zmiany: `PUT /server`, `PUT /hub`, `PUT /server-role`, `POST /restore-defaults`, `POST /federations`,
  `PUT /federations/<grupa>/scope|incoming|link`, `DELETE /federations/<grupa>`;
- odczyt: `GET /state`, `GET /connection`, `GET /export-ca` (publiczny certyfikat CA).

`/backup` (zawiera klucz prywatny CA), `/ui`, `/probe`, `/diag`, `/drops` i `/config` zostają
tylko dla sesji administratora.

Przy włączonym tokenie API żądanie z nagłówkiem `Bearer` nie korzysta z sesji: zły token albo
nieczytelny plik daje 401, a token CSRF nie jest potrzebny. Przy wyłączonym tokenie API wtyczka
ignoruje nagłówek `Authorization` i decyduje sesja. Token API daje pełne uprawnienia
administratora federacji, więc trzymaj go jak hasło administratora i nie wystawiaj tras wtyczki
do internetu bez TLS.

## Sprawdzenie

    docker run --rm --entrypoint /app/venv/bin/python ots-federation/ots:0.3.0 -m pip check
    RUN_DOCKER=1 .venv/bin/pytest tests/test_build.py -q

## Próba całości

Etap 1 (federacja przez hub): `tests/e2e/run.sh`, opis w `README.pl.md`.

Etap 2 (połączenia bezpośrednie, bez huba):

    tests/e2e/run_direct.sh             # buduje obrazy i uruchamia próbę
    SKIP_BUILD=1 tests/e2e/run_direct.sh
    KEEP=1 tests/e2e/run_direct.sh      # zostawia kontenery i dane do oglądania

Skrypt stawia projekty Compose `ofd-a` i `ofd-b` (OTS z wtyczką), `ofd-c` (OTS 1.8.3 bez wtyczki)
i `ofd-tak` (TAK Server 5.8). Wszystkie serwery są w jednej sieci Dockera `ofd-net` i łączą się po
nazwach kontenerów, bo zapora hosta nie przepuszcza ruchu z kontenerów na porty hosta. Sieci
dostają stałe podsieci `10.231.0.0/24`–`10.231.4.0/24`. Inny prefiks ustawisz zmienną
`E2E_SUBNET_PREFIX`, na przykład `E2E_SUBNET_PREFIX=10.232`.

Scenariusze:

1. OTS A z rolą serwera i federacją przychodzącą, OTS B z federacją wychodzącą do A.
2. A łączy się do TAK Servera.
3. TAK Server łączy się do roli serwera A.
4. OTS C bez wtyczki łączy się do roli serwera A.

Obrazu TAK Servera nie ma w repozytorium. Skrypt używa lokalnego obrazu ze zmiennej
`E2E_TAKSERVER_IMAGE` (domyślnie `taklab/takserver:5.8-RELEASE-75`). Bez tego obrazu
scenariusze 2 i 3 kończą się linią `SKIP`. Próba kończy się linią `E2E DIRECT OK` albo kodem 1.
Na koniec skrypt usuwa kontenery, wolumeny i katalog danych oraz sieć `ofd-net`, jeśli sam ją założył.

TAK Server 5.8 przy pierwszym starcie czasem kończy się błędem `FileAlreadyExistsException:
TAKIgniteConfig.xml` i nie przyjmuje połączeń. Skrypt wykrywa ten błąd w dzienniku i raz
restartuje kontener TAK Servera.
