"""services/store_text.py: pasted text → the store page's format. No DB, no network.

CASES is mirrored in impag-admin-app src/utils/__tests__/storeDescription.test.ts.
"""

import pytest

from services.store_text import normalize_store_text

CASES = [
    # Markdown headings, as ChatGPT writes them
    (
        "## Descripción y especificaciones\n\n### ✅ Beneficios y Funciones\n✔ Resistente\n\n### 📏 Especificaciones Técnicas\n**Material:** PET",
        "Descripción y especificaciones:\n\n✅ Beneficios y Funciones:\n✔ Resistente\n\n📏 Especificaciones Técnicas:\nMaterial: PET",
    ),
    # Headings without the colon
    (
        "Beneficios y funciones\n✔ Uno\n📏 Especificaciones técnicas\nPeso: 3 kg\n🔎 Nota\nPuede variar.",
        "Beneficios y funciones:\n✔ Uno\n📏 Especificaciones técnicas:\nPeso: 3 kg\n🔎 Nota:\nPuede variar.",
    ),
    ("**Aplicaciones**\n* Riego\n• Jardín", "Aplicaciones:\n- Riego\n- Jardín"),
    # An emoji list is a list
    ("✅ Fácil de usar\n✅ Ligera\nPara el campo.", "✅ Fácil de usar\n✅ Ligera\nPara el campo."),
    ("✅ Fácil\n💧 Ahorra agua\nPara el campo.", "✅ Fácil\n💧 Ahorra agua\nPara el campo."),
    # Left alone
    ("✅ Resiste el sol y la lluvia.\nOtra línea", "✅ Resiste el sol y la lluvia.\nOtra línea"),
    ("Trampa para mosca\nMaterial: PET", "Trampa para mosca\nMaterial: PET"),
    ("#1 en ventas\nMide 5 * 3 m\n-10 °C a 40 °C", "#1 en ventas\nMide 5 * 3 m\n-10 °C a 40 °C"),
    ("Aplicaciones", "Aplicaciones"),
    # The page can't show a heading with digits: no stray colon
    ("## Kit de 2 L\nIncluye tapa", "Kit de 2 L\nIncluye tapa"),
    ("## Nota: revisa el voltaje\nUno", "Nota: revisa el voltaje\nUno"),
    ("Uno\n---\n***\n##\nDos", "Uno\nDos"),
    ("Especificaciones:\nMaterial:   PET\n\n\n\n- Uno ", "Especificaciones:\nMaterial: PET\n\n- Uno"),
    ("", ""),
]


@pytest.mark.parametrize("text,expected", CASES)
def test_normalizes(text, expected):
    assert normalize_store_text(text) == expected
    # Saving twice changes nothing more.
    assert normalize_store_text(expected) == expected
