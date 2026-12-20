# ots-federation

Federacja dla OpenTAKServer (OTS) 1.8.3: wtyczka OTS z ekranem dla administratora i osobny demon
`ots_federation_daemon`, który łączy się z hubem federacji TAK. Wersja angielska: [README.md](README.md).

Instalacja: [docs/install.md](docs/install.md). Znane ograniczenia: [docs/known-limitations.md](docs/known-limitations.md).

## Stan: etap 1

Etap 1 łączy serwery OTS przez istniejący hub federacji TAK (protokół Federation v2).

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

Czego jeszcze nie ma:

- Roli serwera i połączeń bezpośrednich OTS z OTS albo z TAK Serverem bez huba (etap 2).
- Zaproszeń (etap 3). Do tego czasu drugi serwer wpisuje ręcznie grupę `FED-XXXX` partnera.
- Przekaźników (etap 4).
- Plików i zdjęć (etap 5).
- Misji Data Sync na czystym OTS 1.8.3: zmierzone, jeszcze nie dochodzą (szczegóły w znanych ograniczeniach).

## Co jest potrzebne

- Hub federacji TAK (v2), z którym łączą się oba serwery. Etap 1 nie ma własnego huba.
- Osoba z dostępem do huba, która zarejestruje w nim nasze CA federacji. CA pobierzesz na ekranie
  wtyczki („Serwer i hub”, „Pobierz nasze CA”) albo z `GET /api/plugins/ots-federation/export-ca`.
- CA huba, jego adres i nazwa TLS. Wpisz je na ekranie wtyczki po ustawieniu nazwy naszego serwera.

Zaufanie: wtyczka zapisuje wklejone CA partnera (`partner_ca_pem`) i pokazuje jego odcisk.
W etapie 1 to hub decyduje, które serwery mogą ze sobą rozmawiać. Demon sam nie sprawdza CA partnera.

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
