# =========================================================
# SELEKCJA REDAKCYJNA
#
# Model dostaje ponumerowaną pulę i zwraca numery, nie adresy.
# To jest celowe: URL i nazwa źródła nigdy nie przechodzą przez
# model, tylko doklejamy je z naszych danych po numerze. Dzięki
# temu nie ma jak podać przekręconego albo zmyślonego linku,
# a to jedyna rzecz w tym serwisie, której czytelnik nie
# zweryfikuje samym spojrzeniem na stronę.
# =========================================================

import json
import os
from collections import Counter

from openai import OpenAI

from config import (
    HOURS_BACK,
    DAILY_COUNT,
    MAX_PER_SOURCE_IN_EDITION,
    MAX_VENDOR_IN_EDITION,
    MAX_ORG_IN_EDITION,
    CATEGORIES,
    HISTORY_DAYS,
)
from sources import KIND_LABELS, VENDOR
from history import remember, load_history


# Dopasowanie nazwy kategorii bez względu na wielkość liter.
# Model bywa niekonsekwentny w zapisie, a to nie jest powód,
# żeby odrzucać poprawnie dobraną kategorię.
CATEGORY_LOOKUP = {name.lower(): name for name in CATEGORIES}

client = OpenAI(
    api_key=os.environ["OPENAI_API_KEY"]
)

with open("data/news.json", "r", encoding="utf-8") as f:
    news = json.load(f)

if len(news) < DAILY_COUNT:
    raise ValueError(
        f"Za mało newsów do selekcji: {len(news)}, "
        f"a potrzeba co najmniej {DAILY_COUNT}."
    )


# =========================================================
# PULA DLA MODELU
#
# Lista numerowana zamiast zrzutu JSON-a: czytelniejsza dla
# modelu i wyraźnie oddziela to, co ma ocenić (tytuł, źródło,
# rodzaj źródła), od tego, czego ma nie dotykać (adres).
# =========================================================

lines = []

for index, item in enumerate(news):

    opis = "%s | %s | %s" % (
        item["source"],
        KIND_LABELS.get(item.get("kind", ""), "nieznany rodzaj"),
        item["date"][:16].replace("T", " "),
    )

    # Nadawcę dopisujemy tylko wtedy, gdy różni się od nazwy
    # źródła - inaczej w każdej linii stałoby to samo dwa razy.
    org = item.get("org", "")

    if org and org != item["source"]:
        opis += " | nadawca: %s" % org

    lines.append("[%d] %s" % (index, opis))
    lines.append("    %s" % item["title"])

pool = "\n".join(lines)


prompt = f"""
Jesteś redaktorem serwisu:
"{DAILY_COUNT} rzeczy, które warto dziś wiedzieć o AI".

Masz ponumerowaną listę newsów z ostatnich {HOURS_BACK} godzin.

Wybierz dokładnie {DAILY_COUNT} najważniejszych.

Kryteria:
- znaczenie dla rozwoju AI
- wpływ biznesowy
- nowość
- wiarygodność
- różnorodność tematów
- różnorodność źródeł

Zasady:
- maksymalnie {MAX_PER_SOURCE_IN_EDITION} newsy z jednego źródła
- maksymalnie {MAX_VENDOR_IN_EDITION} newsy z blogów firmowych; blog firmowy
  to materiał własny firmy, a nie niezależne doniesienie, więc traktuj go
  z rezerwą i wybieraj tylko wtedy, gdy samo ogłoszenie jest ważne
- maksymalnie {MAX_ORG_IN_EDITION} newsy od jednego nadawcy; jeśli przy newsie
  podany jest nadawca, liczy się on, a nie nazwa źródła - kilka feedów może
  należeć do tej samej firmy
- unikaj kilku newsów dotyczących dokładnie tego samego wydarzenia
- preferuj newsy z różnych kategorii tematycznych; lista kategorii jest
  niżej, przy opisie pola category
- odrzuć clickbait, autopromocję i drobne aktualizacje produktowe
- nie wymyślaj informacji, których nie ma w tytule; jeśli tytuł jest
  zbyt ogólny, żeby napisać konkretne podsumowanie, wybierz inny news

Dla każdego wybranego newsa zwróć:

- id: numer z listy w nawiasie kwadratowym
- title: krótki tytuł po polsku
- summary: 2 krótkie zdania po polsku
- so_what: jedno konkretne zdanie odpowiadające na pytanie "co z tego wynika?"
- category: dokładnie jedna nazwa z tej listy, przepisana bez zmian
  i bez tłumaczenia na polski:
  {", ".join(CATEGORIES)}

Nie zwracaj adresu ani nazwy źródła - dokleimy je sami po numerze.

Zwróć WYŁĄCZNIE poprawny JSON.
Bez markdownu.
Bez komentarzy.
Bez ```json.

Format:

{{
  "news": [
    {{
      "id": 0,
      "title": "...",
      "summary": "...",
      "so_what": "...",
      "category": "..."
    }}
  ]
}}

NEWSY:

{pool}
"""

# =========================================================
# ZAPYTANIE DO MODELU
#
# Schemat wymusza poprawny JSON po stronie API. Sama prośba
# w prompcie nie wystarczyła: 26.12.2026 model otworzył tytuł
# polskim cudzysłowem zamiast zwykłego i wydanie nie wyszło.
# Ponawianie zostaje na wypadek uciętej albo pustej odpowiedzi.
# =========================================================

MAX_ATTEMPTS = 3

RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "wydanie",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "news": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "title": {"type": "string"},
                            "summary": {"type": "string"},
                            "so_what": {"type": "string"},
                            "category": {"type": "string"},
                        },
                        "required": ["id", "title", "summary", "so_what", "category"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["news"],
            "additionalProperties": False,
        },
    },
}


def ask_model():
    response = client.chat.completions.create(
        model="gpt-5.6",
        messages=[
            {
                "role": "user",
                "content": prompt
            }
        ],
        response_format=RESPONSE_FORMAT,
    )

    text = (response.choices[0].message.content or "").strip()

    try:
        result = json.loads(text)["news"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        print("Odpowiedź modelu:\n")
        print(text)
        raise ValueError(f"model nie zwrócił poprawnego JSON-a ({e!r})")

    if not isinstance(result, list):
        raise ValueError("odpowiedź modelu nie zawiera listy newsów")

    if len(result) != DAILY_COUNT:
        raise ValueError(
            f"model zwrócił {len(result)} newsów zamiast dokładnie {DAILY_COUNT}"
        )

    return result


for attempt in range(1, MAX_ATTEMPTS + 1):
    try:
        chosen = ask_model()
        break
    except ValueError as e:
        print(f"Próba {attempt} z {MAX_ATTEMPTS} nieudana: {e}")
        if attempt == MAX_ATTEMPTS:
            raise


# =========================================================
# SKLEJENIE WYBORU Z NASZYMI DANYMI
#
# Twarde błędy, bo run_daily.sh przerywa wtedy całe wydanie
# i zostaje wczorajsze. Wolimy powtórzone wydanie niż wydanie
# z linkiem prowadzącym gdzie indziej, niż zapowiada tytuł.
# =========================================================

daily = []
used = []

for entry in chosen:

    if not isinstance(entry, dict) or "id" not in entry:
        raise ValueError(f"Wpis bez numeru newsa: {entry}")

    try:
        index = int(entry["id"])
    except (TypeError, ValueError):
        raise ValueError(f"Numer newsa nie jest liczbą: {entry.get('id')!r}")

    if not 0 <= index < len(news):
        raise ValueError(
            f"Model wskazał news numer {index}, a pula ma {len(news)} pozycji."
        )

    if index in used:
        raise ValueError(f"Model wybrał news numer {index} dwa razy.")

    used.append(index)

    original = news[index]

    # Kategoria spoza słownika nie może wywrócić wydania - etykieta
    # nie jest warta stracenia dnia publikacji. Ale na stronę też
    # nie trafi: pusta kategoria oznacza kartę bez etykiety.
    raw_category = entry.get("category", "").strip()
    category = CATEGORY_LOOKUP.get(raw_category.lower(), "")

    if raw_category and not category:
        print(f"Uwaga: kategoria {raw_category!r} spoza słownika - "
              f"news zostaje bez etykiety.")

    daily.append({
        "title": entry.get("title", "").strip(),
        "summary": entry.get("summary", "").strip(),
        "so_what": entry.get("so_what", "").strip(),
        "category": category,
        "source": original["source"],
        "url": original["url"],
    })

for item in daily:
    for field in ("title", "summary", "so_what"):
        if not item[field]:
            raise ValueError(f"Pusty {field} w newsie ze źródła {item['source']}.")


# =========================================================
# KONTROLA SKŁADU WYDANIA
#
# Tu tylko ostrzegamy. Naruszenie limitu to wpadka redakcyjna,
# a nie błąd techniczny - szkoda wywalać całe wydanie dlatego,
# że model wziął trzeci news z jednej redakcji.
# =========================================================

source_counts = Counter(item["source"] for item in daily)

org_counts = Counter(
    news[index].get("org") or news[index]["source"]
    for index in used
)

vendor_count = sum(
    1 for index in used if news[index].get("kind") == VENDOR
)

for source_name, count in source_counts.items():
    if count > MAX_PER_SOURCE_IN_EDITION:
        print(f"Uwaga: {count} newsy z jednego źródła ({source_name}), "
              f"limit to {MAX_PER_SOURCE_IN_EDITION}.")

for org_name, count in org_counts.items():
    if count > MAX_ORG_IN_EDITION:
        print(f"Uwaga: {count} newsy od jednego nadawcy ({org_name}), "
              f"limit to {MAX_ORG_IN_EDITION}.")

if vendor_count > MAX_VENDOR_IN_EDITION:
    print(f"Uwaga: {vendor_count} newsy z blogów firmowych, "
          f"limit to {MAX_VENDOR_IN_EDITION}.")


with open("data/daily.json", "w", encoding="utf-8") as f:
    json.dump(
        daily,
        f,
        ensure_ascii=False,
        indent=2
    )

print(f"Wybrano TOP {DAILY_COUNT} z puli {len(news)} newsów.")

for i, item in enumerate(daily, start=1):
    print(f'{i}. [{item["source"]}] {item["title"]}')


# =========================================================
# HISTORIA
#
# Zapisujemy dopiero tutaj, po udanej selekcji, żeby nieudany
# przebieg nie "spalił" newsów, które nigdy nie trafiły na stronę.
# =========================================================

added, total = remember(daily)

print(f"\nHistoria: dopisano {added}, łącznie {total} zapamiętanych newsów.")


# =========================================================
# ROZKŁAD TEMATÓW Z OSTATNICH DNI
#
# Limity źródeł pilnują, żeby serwis nie był skrótem jednej
# redakcji. Ten rozkład pokazuje rzecz ważniejszą: czy pięć
# newsów dziennie to faktycznie pięć różnych spraw.
#
# Jeśli któraś kategoria tygodniami wychodzi zerem, to sygnał
# do sources.py, a nie do promptu - znaczy, że lista źródeł
# w ogóle nie dostarcza materiału z tego obszaru i żadna
# instrukcja dla modelu tego nie nadrobi.
# =========================================================

recent = load_history()

recent_categories = Counter(
    entry.get("category")
    for entry in recent
    if entry.get("category")
)

if recent_categories:

    # Liczymy osobno wpisy z kategorią: historia sprzed wprowadzenia
    # słownika ich nie ma, więc suma rozkładu bywa mniejsza niż
    # cała historia i bez tego wyglądałoby to na błąd.
    with_category = sum(1 for entry in recent if entry.get("category"))

    print()
    print(f"Tematy z ostatnich {HISTORY_DAYS} dni "
          f"({with_category} z {len(recent)} newsów ma kategorię):")

    for name in CATEGORIES:
        count = recent_categories.get(name, 0)
        mark = "   <-- brak" if count == 0 else ""
        print(f"  {name:<16} {count:2}{mark}")
