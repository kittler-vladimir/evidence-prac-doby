from dataclasses import dataclass

from django.utils import timezone

from leaves.models import ZadostOStav
from timetracking.models import Pohyb, WorkSession

PRITOMEN = "PRITOMEN"
NEPRITOMEN = "NEPRITOMEN"

_BADGE_TRIDY = {
    PRITOMEN: "bg-success",
    NEPRITOMEN: "bg-dark",
}

# Odznak stavu odvozeného z probíhajícího pohybu — jedna barva pro všechny typy
# pohybu (TypPohybu barvu nemá).
_BADGE_TRIDA_POHYBU = "bg-warning text-dark"

_POPISKY = {
    PRITOMEN: "Přítomen",
    NEPRITOMEN: "Nepřítomen",
}


@dataclass(frozen=True)
class StavZamestnance:
    kod: str
    popisek: str
    badge_trida: str
    barva: str = ""


def _stav_z_typu(typ) -> StavZamestnance:
    """Odznak/popisek platného záznamu čerpá přímo z daného TypStavu — nový
    typ založený jen v adminu (bez odkazu na KategoriePrehled) tak funguje
    bez jakéhokoli zásahu do kódu. Záložní bg-secondary pro případ, že by
    typ měl prázdnou barvu."""
    return StavZamestnance(typ.zkratka, typ.nazev, "bg-secondary" if not typ.barva else "", typ.barva)


def _stav_z_pohybu(typ) -> StavZamestnance:
    """Stav zaměstnance v probíhajícím pohybu typu, který se nezobrazuje na
    pracovišti. Kód má prefix a primární klíč typu, aby se nikdy nesrazil
    se zkratkou TypStavu ani s PRITOMEN/NEPRITOMEN (počitadlo v přehledu
    se klíčuje právě kódem)."""
    return StavZamestnance(f"POHYB:{typ.pk}", typ.nazev, _BADGE_TRIDA_POHYBU)


def stavy_zamestnancu(zamestnanci, datum) -> dict:
    """
    Vrátí {employee_id: StavZamestnance} pro danou skupinu zaměstnanců a datum,
    jednou dávkou (3 dotazy celkem, ne 3 na zaměstnance).

    Pravidlo priority: platný záznam typu přítomnosti (TypStavu.je_pritomnost,
    např. home office) > dnes probíhající pohyb typu se zobrazuje_se_na_pracovisti
    vypnutým (stav pojmenovaný podle typu pohybu, např. "Lékař") > Přítomen
    (dle WorkSession) > platný záznam typu nepřítomnosti > Nepřítomen. "Platný" = stav SCHVALENO, ať už schválením
    vedoucím, nebo automaticky u typů se samo-záznamem (vyzaduje_schvaleni=False).

    Stav z pohybu platí jen pro dnešek a jen pro neukončený pohyb v neuzavřené
    WorkSession — za jiná data (kde už pohyb skončil) zůstává "Přítomen".

    "Přítomen" k dnešnímu dni znamená aktuálně odpíchnutou (neuzavřenou)
    WorkSession; pro jiná data stačí jakákoli WorkSession toho dne — pozor,
    `close_open_sessions` otevřené session z minulosti sama neuzavírá, jen je
    označí `[AUTOMATICKY]` pro ruční opravu, takže i zapomenutý odchod se zde
    k danému dni počítá jako přítomnost.
    """
    zamestnanci = list(zamestnanci)
    if not zamestnanci:
        return {}

    sessions = WorkSession.objects.filter(employee__in=zamestnanci, zacatek__date=datum)
    if datum == timezone.localdate():
        sessions = sessions.filter(konec__isnull=True)
    pritomni_ids = set(sessions.values_list("employee_id", flat=True))

    stav_z_pohybu = {}
    if datum == timezone.localdate():
        # Pohyb nesmí překrývat jiný pohyb ve stejném bloku, takže víc
        # otevřených pohybů jednoho zaměstnance se vyskytnout nemůže.
        otevrene_pohyby = Pohyb.objects.filter(
            work_session__in=sessions,
            konec__isnull=True,
            typ__zobrazuje_se_na_pracovisti=False,
        ).select_related("typ", "work_session")
        for pohyb in otevrene_pohyby:
            stav_z_pohybu.setdefault(pohyb.work_session.employee_id, _stav_z_pohybu(pohyb.typ))

    zaznamy_podle_zamestnance = {}
    zaznamy = ZadostOStav.objects.filter(
        employee__in=zamestnanci,
        stav=ZadostOStav.Stav.SCHVALENO,
        datum_od__lte=datum,
        datum_do__gte=datum,
    ).select_related("typ").order_by("-vytvoreno")
    for zaznam in zaznamy:
        zaznamy_podle_zamestnance.setdefault(zaznam.employee_id, []).append(zaznam)

    vysledek = {}
    for zam in zamestnanci:
        zaznamy_zam = zaznamy_podle_zamestnance.get(zam.pk, [])

        pritomnostni_zaznam = next((z for z in zaznamy_zam if z.typ.je_pritomnost), None)
        if pritomnostni_zaznam:
            vysledek[zam.pk] = _stav_z_typu(pritomnostni_zaznam.typ)
            continue

        if zam.pk in stav_z_pohybu:
            vysledek[zam.pk] = stav_z_pohybu[zam.pk]
            continue

        if zam.pk in pritomni_ids:
            vysledek[zam.pk] = StavZamestnance(PRITOMEN, _POPISKY[PRITOMEN], _BADGE_TRIDY[PRITOMEN])
            continue

        if zaznamy_zam:
            vysledek[zam.pk] = _stav_z_typu(zaznamy_zam[0].typ)
        else:
            vysledek[zam.pk] = StavZamestnance(NEPRITOMEN, _POPISKY[NEPRITOMEN], _BADGE_TRIDY[NEPRITOMEN])

    return vysledek


def stav_zamestnance(employee, datum) -> StavZamestnance:
    """Stav jednoho zaměstnance k danému dni — viz stavy_zamestnancu()."""
    return stavy_zamestnancu([employee], datum)[employee.pk]
