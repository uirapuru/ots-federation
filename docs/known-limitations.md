# Znane ograniczenia

Stan po próbie całości z 20 XII 2026 (`tests/e2e/run.sh`): dwa czyste OpenTAK Server 1.8.3
z wtyczką, hub federacji TAK Server 5.7 w lokalnym k3d.

## Misje Data Sync na czystym OTS 1.8.3 nie przechodzą

Pomiar: misja `cw1` założona na serwerze A i dopisana do zakresu A nie pojawiła się na
serwerze B w ciągu 90 s. Etap 1 tylko to mierzy. Misje działały wcześniej z forkiem OTS,
który ma własne poprawki misji. Czysty OTS 1.8.3 tych poprawek nie ma.

Przyczyny widoczne w próbie:

1. Demon pobiera treść misji z Marti przez HTTPS z certyfikatem klienta, domyślnie
   `https://127.0.0.1:8443`. W kontenerze `ots` czystego OTS nikt nie słucha na tym porcie.
   Port 8443 obsługuje kontener `nginx-proxy` z oficjalnego Compose, który przekazuje
   certyfikat klienta do OTS w nagłówku `X-Ssl-Cert`. Wpis z `daemon.log` serwera A:

       WARNING ots_federation_daemon.missions: Grupa FED-XH0B: OTS odmowil przy zdarzeniu misji:
       GET /Marti/api/missions/cw1: [Errno 111] Connection refused

   W diagnostyce A zdarzenie `t-x-m-n` ma powód odrzucenia `marti`.
2. Strona odbierająca przyjmuje misje tylko wtedy, gdy jej własny zakres zawiera misje albo
   zasadę „Wszystko”. Serwer B z zakresem `__ANON__` odrzucił program misji z huba z powodem
   `missions_off`. Do rozstrzygnięcia: czy odbiór misji ma zależeć od zakresu wysyłki.

Obejście do sprawdzenia w osobnym zadaniu: wskazać demonowi `nginx-proxy` zmiennymi
`OTS_FEDERATION_MARTI_HOST` i `OTS_FEDERATION_MARTI_PORT`.

## Wiadomość prywatna do konta partnera, którego nie widać

Demon przekazuje wiadomość prywatną tylko do kont partnera, które już widział w ruchu
przychodzącym. Konto partnera musi więc być w zakresie wysyłki partnera. ATAK pokazuje
w kontaktach tylko konta widoczne na mapie, więc w praktyce warunek jest spełniony.
W próbie wiadomość od `alfa` do `bravo` doszła dopiero po tym, jak serwer B udostępnił
pozycję `bravo`.

## Powrót ruchu po restarcie huba

Po usunięciu poda huba ruch wrócił po 79 s i 99 s (dwie próby). Próg w próbie to 120 s.
Na ten czas składają się:

- zamknięcie starego poda (ok. 33 s),
- start huba,
- przebieg reconcilera, czyli programu przy hubie, który czyta zarejestrowane federacje
  i ustawia je w hubie,
- ponowne połączenie demona (odstęp najwyżej 15 s),
- 30 s przerwy w wysyłce po połączeniu. Demon czeka, aż partner też połączy się z hubem,
  i dopiero wtedy wysyła zaległe wiadomości. Czas ustawia stała `FLUSH_HOLD_S` w kodzie demona.

## Nowy widz widzi dane partnera dopiero po ponownym połączeniu

OTS 1.8.3 ustala grupy urządzenia (ATAK) raz, przy jego pierwszym zdarzeniu po połączeniu.
Konto dodane do widzów federacji, gdy jego urządzenie jest już połączone, nie dostaje danych
partnera. Dane przychodzą po ponownym połączeniu urządzenia z OTS. Próba etapu 2 łączy więc
konto `alfa` ponownie po założeniu każdej nowej federacji.

Nowe połączenie otwórz dopiero wtedy, gdy OTS odnotował rozłączenie starego. W próbie OTS
zamknął nowe połączenie z tym samym UID 2–3 s po tym, jak odnotował rozłączenie starego,
jeśli nowe było już wtedy otwarte.

## Dwie strony jednej federacji muszą mieć tę samą grupę

Do czasu zaproszeń (etap 3) administrator drugiego serwera wpisuje przy zakładaniu federacji
grupę `FED-XXXX` z serwera partnera (pole „Grupa federacji od partnera”, w API pole `group`).
Bez tego każda strona losuje własną grupę i hub nie przepuszcza ruchu.

## Po zmianie grupy przychodzącej stara grupa zostaje

Wtyczka przenosi konto techniczne federacji do nowej grupy przychodzącej. Członkostwa OUT widzów
w poprzedniej grupie zostają, a sama grupa zostaje w OTS. Widzowie nadal widzą stare dane
partnera z tamtej grupy. Usuń te członkostwa ręcznie w panelu OTS, jeśli nie są potrzebne.

Grupą przychodzącą może być tylko nowa grupa albo grupa przychodząca innej federacji tej wtyczki.
Stara grupa po zmianie jest już zwykłą grupą OTS, więc wtyczka nie przyjmie jej jako grupy
przychodzącej nowej federacji. `__ANON__` nigdy nie jest grupą przychodzącą.

## Tryb external: hub i nazwa serwera z pliku .env

W trybie `external` demon bierze adres huba, nazwę TLS huba i nazwę naszego serwera z `.env`
(`OTS_FEDERATION_HUB_ADDRESS`, `OTS_FEDERATION_HUB_SERVER_NAME`, `OTS_FEDERATION_ENV_NAME`).
Zmiana tych pól na ekranie wtyczki nie dochodzi do demona. Po każdej zmianie popraw `.env`
i uruchom kontener demona ponownie. Inaczej ekran i demon pokazują różne wartości.

## Identyfikatory „taklab” w ruchu sieciowym

Demon pochodzi z wcześniejszego projektu. Trzy identyfikatory zostają bez zmian, bo zmiana
zerwałaby zgodność z serwerami i misjami, które już ich używają:

- identyfikator serwera w hubie `taklab-<nazwa serwera>` (`names.py`),
- słowo kluczowe misji `taklab-origin:<serwer>` (oznacza misję założoną przez partnera),
- element `_taklab_origin` w CoT, który demon usuwa przed wysłaniem do partnera.

## Komunikaty demona częściowo po polsku

Część logów i komentarzy w kodzie demona jest po polsku. Kod wtyczki i nowe komunikaty są
po angielsku. Tłumaczenie reszty to osobna praca.

## Połączenia bezpośrednie (etap 2)

Wartości poniżej pochodzą z pomiarów na TAK Server 5.8 i OpenTAK Server 1.8.3.

### OTS 1.8.3 nie wraca po dłuższej przerwie naszego serwera

Gdy nasz serwer federacji był wyłączony około 45 s, proces `fed_daemon` w OTS 1.8.3 kończy się.
API OTS dalej pokazuje `connected: True`. Połączenie nie wraca, dopóki administrator partnera
nie zrestartuje OTS albo nie przełączy (wyłączy i włączy) połączenia federacji. Przy krótkim
restarcie (kilka sekund) OTS łączy się sam. Po stronie TAK Servera nie ma tego problemu:
łączy się ponownie co `reconnectInterval`, także po przerwie 45 s.

### OTS 1.8.3 nie ponawia połączenia po nieudanym pierwszym uzgodnieniu TLS

Gdy pierwsze połączenie `fed_daemon` OTS 1.8.3 kończy się błędem TLS, proces `fed_daemon` się
kończy i nie próbuje ponownie. Tak się dzieje, gdy administrator OTS włączy połączenie, zanim
nasz demon wczyta nową federację przychodzącą. Demon czyta zmiany co 5 s. Próba z 20 XII 2026
(`tests/e2e/run_direct.sh`) pokazała w dzienniku demona `CERTIFICATE_VERIFY_FAILED`, a w OTS
`Federation connection ofd-a is shutting down...` bez kolejnych prób.

Kolejność dla administratorów:

1. Załóż federację przychodzącą na ekranie wtyczki.
2. Poczekaj, aż federacja pojawi się w diagnostyce wtyczki (najwyżej 5 s).
3. Dopiero wtedy administrator OTS włącza połączenie.

Jeśli połączenie nie wstało, administrator OTS wyłącza je i włącza ponownie.

### Jedno odrzucone zdarzenie na początku sesji TAK Servera

TAK Server, który łączy się do naszej roli serwera, wysyła na początku sesji jedno zdarzenie bez
treści CoT. Demon je odrzuca z powodem `convert` (w dzienniku: „zdarzenie bez GeoEvent”), więc
na liście odrzuceń federacji widać jeden wpis bez typu i UID. W próbie z 20 XII 2026 wpis pojawił
się raz na sesję, a wszystkie pozycje przeszły (5 z 5).

### TAK Server nic nie wysyła bez grup federacji

Federata TAK Servera bez przypisanych grup łączy się i przechodzi stan `SERVING`, ale ruch nie
płynie w żadną stronę. Administrator TAK Servera musi przypisać grupy federatowi albo jego CA.
To dotyczy obu kierunków połączenia.

### Odnowiony certyfikat partnera TAK to nowy federat bez grup

TAK Server identyfikuje federata po odcisku SHA-256 certyfikatu klienta. Po odnowieniu certyfikatu
powstaje nowy federat bez grup. Ruch wraca dopiero po przypisaniu grup. Jeśli administrator
TAK Servera ustawi grupy dla całego CA (`federatecagroups`), nowy federat dostaje je automatycznie.

### Wgranie albo usunięcie CA restartuje serwer v2 TAK Servera

Zmiana magazynu CA federacji w TAK Serverze zrywa wszystkie sesje v2 tego serwera.
Połączenia wracają same po czasie ponowienia.

### Partner z pośrednim urzędem certyfikacji

Gdy partner podpisuje certyfikaty pośrednim CA, w polu CA wklej pakiet: certyfikat główny
i wszystkie pośrednie. Samo główne CA nie wystarcza do rozpoznania partnera.
