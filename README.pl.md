# ots-federation

Federacja dla OpenTAKServer (OTS) 1.8.3: wtyczka OTS z ekranem dla administratora i osobny demon
`ots_federation_daemon`, który łączy się z hubem federacji TAK. Wersja angielska: [README.md](README.md).

Instalacja: [docs/install.md](docs/install.md). Znane ograniczenia: [docs/known-limitations.md](docs/known-limitations.md).

## Stan: etap 2

Etap 1 łączy serwery OTS przez istniejący hub federacji TAK (protokół Federation v2).
Etap 2 dodaje połączenia bezpośrednie bez huba.

Co działa. Próba całości na dwóch czystych OTS 1.8.3 i hubie TAK Server 5.7 sprawdza pozycje,
znaczniki, czat, wiadomości prywatne, zmiany zakresu i restart huba. Resztę sprawdzają testy jednostkowe.

- Ekran wtyczki po polsku i po angielsku, tylko dla administratorów OTS.
- Nowa federacja nic nie wysyła, dopóki administrator nie wybierze zakresu: wszystko
  (wymaga potwierdzenia), wybrane grupy albo misje Data Sync.
- Pozycje, znaczniki, rysunki, alarmy, usunięcia, czat ogólny i wiadomości prywatne.
- Dane partnera trafiają do jednej lokalnej grupy przychodzącej. Administrator wybiera, kto je widzi.
- Zmiana zakresu i grupy przychodzącej działa po około 5 sekundach, bez restartu OTS i demona.
- Diagnostyka (połączenie z hubem, liczniki, odrzucone wiadomości, próba połączenia), eksport CA i kopia zapasowa.
- Demon działa w kontenerze OTS (domyślnie) albo w osobnym kontenerze.

Etap 2, połączenia bezpośrednie bez huba:

- Wychodzące: demon łączy się z adresem partnera (TAK Server 5.8 albo OTS). Administrator wkleja CA
  partnera (jeden certyfikat albo pakiet z pośrednimi). Zaufanie jest przypięte do tego pakietu.
- Przychodzące (rola serwera): wtyczka wystawia certyfikat serwera, demon słucha na porcie, który
  publikujesz (domyślnie 9001), a partner z certyfikatem z wklejonego CA łączy się do nas.
- Sekcja „Dane dla partnera” podaje partnerowi nazwę naszego serwera, adres, port, CA i odcisk.
- Etykiety grup partnera (`partner_groups`) sprawiają, że OTS 1.8.3 bez wtyczki przyjmuje nasze zdarzenia.
- Zakres, filtry i reguły routingu są te same co przy hubie. Łącza bezpośrednie i hub działają równolegle.
- Instrukcje dla administratora partnera (REST TAK Servera 5.8, OTS 1.8.3) są w [docs/install.md](docs/install.md).

Czego jeszcze nie ma:

- Zaproszeń (etap 3). Do tego czasu drugi serwer wpisuje ręcznie grupę `FED-XXXX` partnera.
- Przekaźników (etap 4).
- Plików i zdjęć (etap 5).
- Misji Data Sync na czystym OTS 1.8.3: zmierzone, jeszcze nie dochodzą (szczegóły w znanych ograniczeniach).

## Co jest potrzebne

- Dla ścieżki przez hub: hub federacji TAK (v2), z którym łączą się oba serwery. Wtyczka nie ma własnego huba.
- Dla ścieżki bezpośredniej: adres i CA partnera, a przy połączeniach przychodzących otwarty port (zob. instalacja).
- Osoba z dostępem do huba, która zarejestruje w nim nasze CA federacji. CA pobierzesz na ekranie
  wtyczki („Serwer i hub”, „Pobierz nasze CA”) albo z `GET /api/plugins/ots-federation/export-ca`.
- CA huba, jego adres i nazwa TLS: na ekranie wtyczki albo w zmiennych wdrożenia
  (`OTS_FEDERATION_HUB_*`, opis w docs/install.md).

Po instalacji wtyczka działa bez wizyty na ekranie. Nazwę naszego serwera bierze z `OTS_FQDN`,
CA federacji zakłada przy pierwszym starcie, a rolę serwera włącza na porcie 9001. Zmienne
wdrożenia i ekran zastępują te wartości. „Przywróć ustawienia domyślne” usuwa wartości zapisane
na ekranie.

Zaufanie: wtyczka zapisuje wklejone CA partnera (`partner_ca_pem`) i pokazuje jego odcisk.
Przy łączu przez hub to hub decyduje, które serwery mogą ze sobą rozmawiać. Demon nie sprawdza wtedy CA partnera.
Przy połączeniu bezpośrednim demon przyjmuje tylko partnera, którego certyfikat pochodzi z wklejonego
pakietu CA. Nazwa hosta w certyfikacie partnera nie jest podstawą zaufania.

Nie włączaj jednocześnie wbudowanej federacji OTS na tym samym serwerze. Działanie obu naraz nie
jest sprawdzone, a te same dane mogą pójść dwa razy.

## Konta zakładane przez wtyczkę

- `fed_daemon`: konto administratora OTS, którego demon używa do API OTS. Hasło jest losowe i leży
  w `<OTS_DATA_FOLDER>/federation/daemon-admin.secret` z prawami 0600.
- `fed_FED_XXXX`: jedno konto techniczne na federację. Ma certyfikat klienta i zapisuje dane
  partnera do grupy przychodzącej.

Wtyczka ukrywa oba rodzaje kont na listach widzów. Usunięcie federacji usuwa jej konto techniczne.

## Praca nad kodem

    uv venv -p 3.12 .venv
    uv pip install --python .venv/bin/python -e ".[daemon,dev]"
    .venv/bin/pytest tests -q
    .venv/bin/python -m ots_federation_daemon

Zależności demona są tylko w extra `daemon` i trafiają do osobnego venv.
Wtyczka nie dokłada zależności do venv OTS.

`tests/e2e/run.sh` uruchamia próbę całości: dwa OTS w Docker Compose i hub federacji TAK w lokalnym
klastrze Kubernetes (k3d). Hub musi przyjmować federacje z ConfigMap (`tests/e2e/register_hub.py`).
Huba nie ma w tym repozytorium. Opisz swój w `tests/e2e/hub.env` (wzór: `tests/e2e/hub.env.example`).

Demon powstał z sidecara federacji wcześniejszego, prywatnego projektu. Stamtąd pochodzą nazwy
metryk (`fed_sidecar_*`) i kilka identyfikatorów w ruchu sieciowym (szczegóły w znanych ograniczeniach).

Licencja: GPL-3.0-or-later.
