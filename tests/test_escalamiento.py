from datetime import datetime, timedelta

from src.dominio.escalamiento import (
    categoria_efectiva,
    excede_objetivo,
    hora_cruce_tiempo_excedido,
    umbral_alcanzado_en,
)

T = datetime(2026, 12, 16, 7, 0)


def _min(n):
    return T + timedelta(minutes=n)


def test_escala_241min():
    cat, esc, motivo = categoria_efectiva(4, T, _min(241))
    assert (cat, esc) == (3, True)
    assert motivo == "escalada de C4 a C3: espera 241 min > 2 x 120 min"


def test_no_escala_240min():
    assert categoria_efectiva(4, T, _min(240)) == (4, False, None)


def test_motivo_techo_240min30s():
    cat, esc, motivo = categoria_efectiva(
        4, T, T + timedelta(seconds=14430)
    )
    assert esc is True
    assert motivo == "escalada de C4 a C3: espera 241 min > 2 x 120 min"


def test_c1_no_escala():
    assert categoria_efectiva(1, T, _min(300)) == (1, False, None)


def test_c2_no_escala():
    assert categoria_efectiva(2, T, _min(100)) == (2, False, None)


def test_c5_sube_a_c4():
    cat, esc, _ = categoria_efectiva(5, T, _min(481))
    assert (cat, esc) == (4, True)


def test_c4_sube_a_c3_no_a_c2():
    cat, esc, _ = categoria_efectiva(4, T, _min(1000))
    assert (cat, esc) == (3, True)


def test_umbral_estricto_en_segundos():
    # exactamente 2*objetivo en segundos: no escala
    assert categoria_efectiva(3, T, T + timedelta(minutes=120)) == (
        3,
        False,
        None,
    )
    # 1 segundo mas: escala
    cat, esc, _ = categoria_efectiva(3, T, T + timedelta(minutes=120, seconds=1))
    assert (cat, esc) == (2, True)


def test_pac104_umbral_1100_estricto():
    # PAC-104: C4, hora_triage 07:00, umbral = 07:00 + 240 min = 11:00
    triage = datetime(2026, 12, 16, 7, 0)
    assert categoria_efectiva(4, triage, datetime(2026, 12, 16, 10, 59, 59)) == (
        4, False, None
    )
    assert categoria_efectiva(4, triage, datetime(2026, 12, 16, 11, 0, 0)) == (
        4, False, None
    )
    cat, esc, _ = categoria_efectiva(4, triage, datetime(2026, 12, 16, 11, 0, 1))
    assert (cat, esc) == (3, True)


def test_nunca_mas_de_una_categoria():
    # C5 con 10 h de espera -> C4, nunca C3
    cat, esc, _ = categoria_efectiva(5, T, T + timedelta(hours=10))
    assert (cat, esc) == (4, True)
    # C3 con espera enorme -> C2, nunca C1
    cat, esc, _ = categoria_efectiva(3, T, T + timedelta(hours=100))
    assert (cat, esc) == (2, True)
    # C1 y C2 nunca escalan con cualquier espera
    for cat_ in (1, 2):
        for horas in (1, 10, 1000):
            assert categoria_efectiva(cat_, T, T + timedelta(hours=horas)) == (
                cat_, False, None
            )


def test_excede_objetivo_activo():
    assert excede_objetivo(3, T, _min(61)) is True


def test_no_excede_en_objetivo():
    assert excede_objetivo(3, T, _min(60)) is False


def test_c1_excede_con_1s():
    assert excede_objetivo(1, T, T + timedelta(seconds=1)) is True


def test_hora_cruce_usa_cat_original():
    assert hora_cruce_tiempo_excedido(4, T) == datetime(2026, 12, 16, 9, 0)
    assert umbral_alcanzado_en(4, T) == datetime(2026, 12, 16, 11, 0)
