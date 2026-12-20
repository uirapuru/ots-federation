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

## Docker

    scripts/build.sh --images

Powstają obrazy `ots-federation/ots:<wersja>` (oficjalny OTS 1.8.3 z wtyczką w `/app/venv`
i demonem w `/app/federation-venv`, ustawione `OTS_FEDERATION_DAEMON_PYTHON`) oraz
`ots-federation/daemon:<wersja>` (sam demon, tryb `external`). Inny obraz bazowy:
`scripts/build.sh --ots-image <obraz>`.

Fragment `deploy/compose/compose.federation.yaml` dokładasz do oficjalnego `compose.yaml`:

    docker compose -f compose.yaml -f deploy/compose/compose.federation.yaml up -d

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

- `OTS_FEDERATION_ENV_NAME`, `OTS_FEDERATION_HUB_ADDRESS`, `OTS_FEDERATION_HUB_SERVER_NAME`: nazwa serwera i adres huba federacji.
  Wpisz te same wartości co na ekranie wtyczki: demon w trybie `external` nie czyta ich z wtyczki,
- `OTS_RABBITMQ_USERNAME`, `OTS_RABBITMQ_PASSWORD` (oraz `OTS_RABBITMQ_SERVER_ADDRESS`, domyślnie `rabbitmq`): dostęp do RabbitMQ,
- `OTS_FEDERATION_COT_HOST`: ta sama nazwa usługi CoT SSL co dla wtyczki,
- `OTS_FEDERATION_DATA`: nazwa wolumenu (albo ścieżka katalogu) zamontowanego jako `/app/ots` w oficjalnym `compose.yaml`; musi się zgadzać, inaczej demon nie zobaczy CA ani plików federacji.

Hasło konta technicznego `fed_daemon` demon czyta z pliku `FED_OTS_ADMIN_PASSWORD_FILE`
(`/app/ots/federation/daemon-admin.secret`), który zakłada wtyczka. Brak lub pusty plik:
demon czeka bezczynnie i co 5 s czyta ustawienia od nowa; gdy wtyczka utworzy plik, demon startuje sam. Obraz demona działa jako uid 1000, gid 1024, jak użytkownik `ots` w obrazie OTS.

## Sprawdzenie

    docker run --rm --entrypoint /app/venv/bin/python ots-federation/ots:0.1.0 -m pip check
    RUN_DOCKER=1 .venv/bin/pytest tests/test_build.py -q
