import re
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, Client
from django.urls import reverse
from django.utils import timezone

from django_celery_beat.models import PeriodicTask

from accounts.models import User, Employee, Funkce, Sekce, Odbor, Oddeleni, TypUvazku, CasovyBlokUvazku
from timetracking.opravy import ZNACKA_POHYB, ZNACKA_SESSION, zaznamy_k_oprave
from timetracking.bilance import format_minut, rozdel_na_tydny, secti
from timetracking.forms import WorkSessionOpravitForm, WorkSessionRucneForm, PohybRucneForm
from timetracking.models import WorkSession, WorkdaySummary, TypPohybu, Pohyb, popis_intervalu
from timetracking.tasks import close_open_sessions as close_open_sessions_task


def vytvor_zamestnance(email="zamestnanec@example.com", osobni_cislo="0001"):
    user = User.objects.create_user(
        username=email, email=email, password="testpass123",
        first_name="Test", last_name="Zaměstnanec",
    )
    sekce = Sekce.objects.create(nazev="Sekce", kod=f"S-{osobni_cislo}")
    odbor = Odbor.objects.create(sekce=sekce, nazev="Odbor", kod=f"O-{osobni_cislo}")
    oddeleni = Oddeleni.objects.create(odbor=odbor, nazev="Oddělení", kod=f"OD-{osobni_cislo}")
    typ_uvazku = TypUvazku.objects.create(
        nazev="Plný úvazek", hodiny_denne=8, hodiny_tyydne=40,
    )
    return Employee.objects.create(
        user=user, osobni_cislo=osobni_cislo, oddeleni=oddeleni,
        typ_uvazku=typ_uvazku, datum_nastupu=timezone.localdate(),
    )


class PohybModelTests(TestCase):
    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typ_neuznavany = TypPohybu.objects.create(
            nazev="Oběd", zkratka="OB", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        self.typ_uznavany = TypPohybu.objects.create(
            nazev="Placená přestávka", zkratka="PP", zapocitani_pruzna=TypPohybu.Zapocitani.ANO,
        )
        zacatek = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
        self.session = WorkSession.objects.create(
            employee=self.employee, zacatek=zacatek,
            konec=zacatek + timedelta(hours=8),
        )

    def test_pohyb_musi_byt_uvnitr_session(self):
        pohyb = Pohyb(
            work_session=self.session,
            typ=self.typ_neuznavany,
            zacatek=self.session.zacatek - timedelta(hours=1),
            konec=self.session.zacatek,
        )
        with self.assertRaises(ValidationError):
            pohyb.full_clean()

    def test_prekryvajici_se_pohyby_jsou_odmitnuty(self):
        Pohyb.objects.create(
            work_session=self.session,
            typ=self.typ_neuznavany,
            zacatek=self.session.zacatek + timedelta(hours=1),
            konec=self.session.zacatek + timedelta(hours=2),
        )
        prekryvajici = Pohyb(
            work_session=self.session,
            typ=self.typ_neuznavany,
            zacatek=self.session.zacatek + timedelta(hours=1, minutes=30),
            konec=self.session.zacatek + timedelta(hours=2, minutes=30),
        )
        with self.assertRaises(ValidationError):
            prekryvajici.full_clean()

    def test_neuznavany_pohyb_se_odecte_z_odpracovane_doby(self):
        Pohyb.objects.create(
            work_session=self.session,
            typ=self.typ_neuznavany,
            zacatek=self.session.zacatek + timedelta(hours=1),
            konec=self.session.zacatek + timedelta(hours=1, minutes=30),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        # 8h session - 30min povinná přestávka (>6h) - 30min neuznaný pohyb
        self.assertEqual(souhrn.pohyby_minuty, 30)
        self.assertEqual(souhrn.odpracovane_minuty, 8 * 60 - 30 - 30)

    def test_uznavany_pohyb_se_neodecita(self):
        Pohyb.objects.create(
            work_session=self.session,
            typ=self.typ_uznavany,
            zacatek=self.session.zacatek + timedelta(hours=1),
            konec=self.session.zacatek + timedelta(hours=1, minutes=30),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        self.assertEqual(souhrn.pohyby_minuty, 0)
        self.assertEqual(souhrn.odpracovane_minuty, 8 * 60 - 30)

    def test_pohyb_v_otevrenem_bloku_se_neodecita_predcasne(self):
        # Jiný den než setUp's self.session, ať se souhrny nesčítají dohromady.
        # Uzavřený blok ten den (60 min), bez přestávky (< 6h práh).
        uzavreny_den = (self.session.zacatek - timedelta(days=1)).replace(hour=6, minute=0)
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=uzavreny_den,
            konec=uzavreny_den + timedelta(minutes=60),
        )
        # Ještě otevřený blok se stejným dnem, s pohybem uvnitř.
        otevreny_blok = WorkSession.objects.create(
            employee=self.employee, zacatek=uzavreny_den + timedelta(hours=2),
        )
        Pohyb.objects.create(
            work_session=otevreny_blok,
            typ=self.typ_neuznavany,
            zacatek=otevreny_blok.zacatek + timedelta(minutes=10),
            konec=otevreny_blok.zacatek + timedelta(minutes=40),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, uzavreny_den.date())
        # Pohyb v ještě otevřeném bloku nesmí odečítat z už uzavřeného bloku.
        self.assertEqual(souhrn.hrube_minuty, 60)
        self.assertEqual(souhrn.pohyby_minuty, 0)
        self.assertEqual(souhrn.odpracovane_minuty, 60)


class PruznaPracovniDobaPohybTests(TestCase):
    """Pohyb se 'zapocitani_pruzna' = JADRO se u pružné pracovní
    doby počítá do odpracované doby jen v jádrové (pevné) části úvazku."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PRUZNA
        self.employee.typ_uvazku.save()
        CasovyBlokUvazku.objects.create(
            typ_uvazku=self.employee.typ_uvazku,
            blok_od="09:00",
            blok_do="14:00",
        )
        self.typ = TypPohybu.objects.create(
            nazev="Placená přestávka", zkratka="PP",
            zapocitani_pruzna=TypPohybu.Zapocitani.JADRO,
        )
        # Sestaveno přes make_aware/combine (ne .replace() na aware "now"),
        # aby čas 07:00 byl skutečně lokální čas 07:00 a ne 07:00 UTC, které
        # se v letním čase (UTC+2) posouvá na 09:00 lokálně a spadá do jádra.
        zacatek = timezone.make_aware(
            datetime.combine(timezone.localdate(), time(7, 0))
        )
        self.session = WorkSession.objects.create(
            employee=self.employee, zacatek=zacatek,
            konec=zacatek + timedelta(hours=9),
        )

    def test_zapocitani_ano_se_neodecita_ani_mimo_jadro(self):
        """„Započítává se“ u pružné doby: pohyb mimo jádro (7:00–9:00) se neodečte vůbec."""
        typ = TypPohybu.objects.create(
            nazev="Placená přestávka", zkratka="PX",
            zapocitani_pruzna=TypPohybu.Zapocitani.ANO,
        )
        Pohyb.objects.create(
            work_session=self.session, typ=typ,
            zacatek=self.session.zacatek, konec=self.session.zacatek + timedelta(hours=2),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        self.assertEqual(souhrn.pohyby_minuty, 0)

    def test_zapocitani_ne_odecte_cely_pohyb_i_uvnitr_jadra(self):
        """„Nezapočítává se“ u pružné doby: pohyb 10:00–11:00 uvnitř jádra se odečte celý."""
        typ = TypPohybu.objects.create(
            nazev="Lékař", zkratka="LX", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        Pohyb.objects.create(
            work_session=self.session, typ=typ,
            zacatek=self.session.zacatek + timedelta(hours=3),
            konec=self.session.zacatek + timedelta(hours=4),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        self.assertEqual(souhrn.pohyby_minuty, 60)

    def test_pohyb_cely_uvnitr_jadra_se_neodecita(self):
        Pohyb.objects.create(
            work_session=self.session, typ=self.typ,
            zacatek=self.session.zacatek + timedelta(hours=3),  # 10:00
            konec=self.session.zacatek + timedelta(hours=3, minutes=30),  # 10:30
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        self.assertEqual(souhrn.pohyby_minuty, 0)

    def test_pohyb_cely_mimo_jadro_se_odecita_cely(self):
        Pohyb.objects.create(
            work_session=self.session, typ=self.typ,
            zacatek=self.session.zacatek + timedelta(minutes=30),  # 07:30
            konec=self.session.zacatek + timedelta(hours=1),  # 08:00
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        self.assertEqual(souhrn.pohyby_minuty, 30)

    def test_pohyb_castecne_v_jadru_se_odecita_jen_mimo_jadro(self):
        Pohyb.objects.create(
            work_session=self.session, typ=self.typ,
            zacatek=self.session.zacatek + timedelta(hours=1, minutes=30),  # 08:30
            konec=self.session.zacatek + timedelta(hours=2, minutes=30),  # 09:30
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        # 08:30-09:00 mimo jádro (30 min), 09:00-09:30 v jádru (30 min).
        self.assertEqual(souhrn.pohyby_minuty, 30)

    def test_pevna_pracovni_doba_se_jadrem_neomezuje(self):
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PEVNA
        self.employee.typ_uvazku.save()
        Pohyb.objects.create(
            work_session=self.session, typ=self.typ,
            zacatek=self.session.zacatek + timedelta(minutes=30),  # 07:30, mimo jádro
            konec=self.session.zacatek + timedelta(hours=1),  # 08:00
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.session.zacatek.date())
        self.assertEqual(souhrn.pohyby_minuty, 0)


class PevnaPracovniDobaVypocetTests(TestCase):
    """Issue #47 — u pevné pracovní doby se odpracovaná doba ořízne na časové
    bloky zaškrtnuté pro daný den v týdnu; mimo blok se nepočítá nic (ani jako
    práce, ani jako přesčas/nedostatek) a pohyby se nikdy neodečítají."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PEVNA
        self.employee.typ_uvazku.save()
        dnes = timezone.localdate()
        self.pondeli = dnes - timedelta(days=dnes.weekday())
        self.patek = self.pondeli + timedelta(days=4)
        self.sobota = self.pondeli + timedelta(days=5)
        # Přesně scénář ze zadání: po-čt jeden (delší) blok, pátek kratší blok.
        CasovyBlokUvazku.objects.create(
            typ_uvazku=self.employee.typ_uvazku,
            blok_od="07:30", blok_do="16:15",
            pondeli=True, utery=True, streda=True, ctvrtek=True,
        )
        CasovyBlokUvazku.objects.create(
            typ_uvazku=self.employee.typ_uvazku,
            blok_od="07:30", blok_do="15:00",
            patek=True,
        )

    @staticmethod
    def _cas(datum, hodina, minuta=0):
        return timezone.make_aware(datetime.combine(datum, time(hodina, minuta)))

    def test_cas_mimo_blok_se_neodecita(self):
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 7, 0),
            konec=self._cas(self.pondeli, 17, 0),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.pondeli)
        self.assertEqual(souhrn.hrube_minuty, 525)  # jen 07:30–16:15, ne celých 10h
        self.assertEqual(souhrn.prestavka_minuty, 30)
        self.assertEqual(souhrn.odpracovane_minuty, 495)

    def test_den_bez_zadaneho_bloku_da_nulu(self):
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.sobota, 9, 0),
            konec=self._cas(self.sobota, 12, 0),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.sobota)
        self.assertEqual(souhrn.hrube_minuty, 0)
        self.assertEqual(souhrn.odpracovane_minuty, 0)

    def test_patecni_blok_je_kratsi_nez_v_tydnu(self):
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.patek, 7, 30),
            konec=self._cas(self.patek, 15, 0),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.patek)
        self.assertEqual(souhrn.hrube_minuty, 450)  # 7h30min, ne 8h45min jako po-čt
        self.assertEqual(souhrn.odpracovane_minuty, 420)

    def test_pohyb_se_zapocitanim_pevna_ano_se_neodecita(self):
        """Výchozí „započítává se“ u pevné doby: pohyb uvnitř bloku odpracovanou
        dobu nesnižuje, i když u pružné doby by se odečetl (zapocitani_pruzna=NE)."""
        typ = TypPohybu.objects.create(
            nazev="Oběd", zkratka="OB", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        session = WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 7, 30),
            konec=self._cas(self.pondeli, 16, 15),
        )
        Pohyb.objects.create(
            work_session=session, typ=typ,
            zacatek=self._cas(self.pondeli, 12, 0),
            konec=self._cas(self.pondeli, 12, 30),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.pondeli)
        self.assertEqual(souhrn.pohyby_minuty, 0)
        self.assertEqual(souhrn.odpracovane_minuty, 495)

    def _pohyb_v_poledne(self, zapocitani_pevna, od=(12, 0), do=(12, 30)):
        typ = TypPohybu.objects.create(
            nazev="Lékař", zkratka="LE", zapocitani_pevna=zapocitani_pevna,
        )
        session = WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 7, 30),
            konec=self._cas(self.pondeli, 16, 15),
        )
        Pohyb.objects.create(
            work_session=session, typ=typ,
            zacatek=self._cas(self.pondeli, *od), konec=self._cas(self.pondeli, *do),
        )
        return WorkdaySummary.prepocitej(self.employee, self.pondeli)

    def test_pohyb_se_zapocitanim_pevna_ne_odecte_cast_uvnitr_bloku(self):
        souhrn = self._pohyb_v_poledne(TypPohybu.Zapocitani.NE)
        self.assertEqual(souhrn.pohyby_minuty, 30)
        self.assertEqual(souhrn.odpracovane_minuty, 465)  # 525 − 30 přestávka − 30 pohyb
        self.assertEqual(souhrn.prescos_minuty, -30)

    def test_pohyb_se_zapocitanim_pevna_ne_odecte_jen_cast_v_bloku(self):
        """Pohyb 6:30–8:30 začíná před blokem (7:30) — odečte se jen hodina uvnitř něj."""
        souhrn = self._pohyb_v_poledne(TypPohybu.Zapocitani.NE, od=(7, 0), do=(8, 30))
        self.assertEqual(souhrn.pohyby_minuty, 60)

    def test_pohyb_se_zapocitanim_pevna_ne_cely_mimo_blok_se_neodecte(self):
        souhrn = self._pohyb_v_poledne(TypPohybu.Zapocitani.NE, od=(16, 15), do=(16, 15))
        self.assertEqual(souhrn.pohyby_minuty, 0)

    def test_zapocitani_pro_vybere_volbu_podle_druhu_pracovni_doby(self):
        typ = TypPohybu.objects.create(
            nazev="Lékař", zkratka="LE",
            zapocitani_pevna=TypPohybu.Zapocitani.ANO,
            zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        pevny = self.employee.typ_uvazku
        pruzny = TypUvazku.objects.create(
            nazev="Pružná", hodiny_denne=8, hodiny_tyydne=40,
            druh_pracovni_doby=TypUvazku.DruhPracovniDoby.PRUZNA,
        )
        self.assertEqual(typ.zapocitani_pro(pevny), TypPohybu.Zapocitani.ANO)
        self.assertEqual(typ.zapocitani_pro(pruzny), TypPohybu.Zapocitani.NE)

    def test_bloky_s_mezerou_jedne_minuty_jsou_souvisly_blok(self):
        """Konec 15:17 a další začátek 15:18 je jeden souvislý blok — minuta
        mezi nimi se neztratí (celé 7:30–16:15 = norma, bilance 0)."""
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 7, 11), konec=self._cas(self.pondeli, 15, 17),
        )
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 15, 18), konec=self._cas(self.pondeli, 16, 15),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.pondeli)
        self.assertEqual(souhrn.hrube_minuty, 525)
        self.assertEqual(souhrn.odpracovane_minuty, 495)
        self.assertEqual(souhrn.prescos_minuty, 0)

    def test_bloky_s_mezerou_dvou_minut_zustavaji_oddelene(self):
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 7, 30), konec=self._cas(self.pondeli, 15, 17),
        )
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(self.pondeli, 15, 19), konec=self._cas(self.pondeli, 16, 15),
        )
        souhrn = WorkdaySummary.prepocitej(self.employee, self.pondeli)
        self.assertEqual(souhrn.hrube_minuty, 523)  # 467 + 56, mezera 15:17–15:19 se nepočítá

    def test_den_bez_session_neni_ovlivnen(self):
        souhrn = WorkdaySummary.prepocitej(self.employee, self.pondeli)
        self.assertEqual(souhrn.hrube_minuty, 0)
        self.assertEqual(souhrn.odpracovane_minuty, 0)

    def _odpracuj(self, datum, od, do):
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=self._cas(datum, *od),
            konec=self._cas(datum, *do),
        )
        return WorkdaySummary.prepocitej(self.employee, datum)

    def test_cely_pondelni_blok_je_presne_norma(self):
        """Norma pevné doby je čistá doba bloků dne (8 h 15 min po–čt), ne paušální
        hodiny_denne (8 h) — odpracovaný celý blok nedává přesčas."""
        souhrn = self._odpracuj(self.pondeli, (7, 30), (16, 15))
        self.assertEqual(souhrn.odpracovane_minuty, 495)
        self.assertEqual(souhrn.prescos_minuty, 0)

    def test_cely_patecni_blok_nedava_nedostatek(self):
        """Pátek 7:30–15:00 je 7 h čistého času — odpracovaný celý blok je
        vyrovnaná bilance, ne nedostatek 1 h proti 8 h denně."""
        souhrn = self._odpracuj(self.patek, (7, 30), (15, 0))
        self.assertEqual(souhrn.odpracovane_minuty, 420)
        self.assertEqual(souhrn.prescos_minuty, 0)

    def test_kratsi_prace_nez_blok_je_nedostatek(self):
        souhrn = self._odpracuj(self.patek, (8, 30), (15, 0))
        self.assertEqual(souhrn.odpracovane_minuty, 360)
        self.assertEqual(souhrn.prescos_minuty, -60)

    def test_tydenni_bilance_celych_bloku_je_nulova(self):
        souhrny = [
            self._odpracuj(self.pondeli + timedelta(days=i), (7, 30), (16, 15))
            for i in range(4)
        ] + [self._odpracuj(self.patek, (7, 30), (15, 0))]
        self.assertEqual(sum(x.odpracovane_minuty for x in souhrny), 40 * 60)
        self.assertEqual(sum(x.prescos_minuty for x in souhrny), 0)

    def test_den_bez_bloku_ma_nulovou_normu(self):
        souhrn = self._odpracuj(self.sobota, (8, 0), (12, 0))
        self.assertEqual(souhrn.odpracovane_minuty, 0)
        self.assertEqual(souhrn.prescos_minuty, 0)

    def test_pruzna_doba_ma_dal_normu_hodiny_denne(self):
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PRUZNA
        self.employee.typ_uvazku.save()
        souhrn = self._odpracuj(self.patek, (7, 30), (15, 0))
        self.assertEqual(souhrn.odpracovane_minuty, 420)
        self.assertEqual(souhrn.prescos_minuty, -60)  # 7 h − 8 h denně


class SignalLokalniDatumTests(TestCase):
    """
    Signály musí přepočítat souhrn lokálního (pražského) dne, ne dne v UTC —
    blok začínající po půlnoci místního času leží v UTC ještě v předchozím dni.
    """

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.den = date(2026, 3, 10)  # zimní čas, UTC+1
        self.predchozi_den = self.den - timedelta(days=1)
        # 00:30–02:30 v Praze = 23:30–01:30 UTC, začátek tedy v UTC spadá do 9. 3.
        # V UTC stejně jako timezone.now() v pohledech i hodnoty načtené z DB.
        self.zacatek = timezone.make_aware(
            datetime.combine(self.den, time(0, 30))
        ).astimezone(dt_timezone.utc)
        self.session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek,
            konec=self.zacatek + timedelta(hours=2),
        )

    def test_uzavreni_bloku_po_pulnoci_prepocita_lokalni_den(self):
        self.assertEqual(self.zacatek.date(), self.predchozi_den)
        souhrn = WorkdaySummary.objects.get(employee=self.employee, datum=self.den)
        self.assertEqual(souhrn.hrube_minuty, 120)
        self.assertEqual(souhrn.odpracovane_minuty, 120)
        self.assertFalse(
            WorkdaySummary.objects.filter(employee=self.employee, datum=self.predchozi_den).exists()
        )

    def test_uzavreni_pohybu_prepocita_lokalni_den(self):
        typ = TypPohybu.objects.create(nazev="Oběd", zkratka="OB")
        Pohyb.objects.create(
            work_session=self.session, typ=typ,
            zacatek=self.zacatek + timedelta(minutes=30),
            konec=self.zacatek + timedelta(minutes=50),
        )
        souhrn = WorkdaySummary.objects.get(employee=self.employee, datum=self.den)
        self.assertEqual(souhrn.pohyby_minuty, 20)
        self.assertEqual(souhrn.odpracovane_minuty, 100)
        self.assertFalse(
            WorkdaySummary.objects.filter(employee=self.employee, datum=self.predchozi_den).exists()
        )

    def test_smazani_bloku_prepocita_lokalni_den(self):
        self.session.delete()
        souhrn = WorkdaySummary.objects.get(employee=self.employee, datum=self.den)
        self.assertEqual(souhrn.hrube_minuty, 0)
        self.assertFalse(
            WorkdaySummary.objects.filter(employee=self.employee, datum=self.predchozi_den).exists()
        )


def mistni(den, hodina, minuta, sekunda=0):
    return timezone.make_aware(datetime.combine(den, time(hodina, minuta, sekunda)))


class PopisIntervaluTests(SimpleTestCase):
    def test_stejny_den(self):
        den = date(2026, 9, 22)
        self.assertEqual(popis_intervalu(mistni(den, 7, 59), mistni(den, 13, 14)), "22. 9. 7:59–13:14")

    def test_pres_pulnoc(self):
        self.assertEqual(
            popis_intervalu(mistni(date(2026, 9, 21), 6, 39), mistni(date(2026, 9, 22), 7, 59, 23)),
            "21. 9. 6:39 – 22. 9. 7:59",
        )

    def test_otevreny_konec(self):
        self.assertEqual(popis_intervalu(mistni(date(2026, 9, 22), 8, 5), None), "22. 9. 8:05 – (probíhá)")

    def test_utc_hodnota_se_zobrazi_v_mistnim_case(self):
        zacatek = mistni(date(2026, 9, 22), 0, 30).astimezone(dt_timezone.utc)
        self.assertEqual(popis_intervalu(zacatek, zacatek + timedelta(hours=1)), "22. 9. 0:30–1:30")


class HlaskaPrekryvuTests(TestCase):
    """Chybová hláška o překryvu musí říct, s čím se záznam kryje — jinak nejde
    poznat, že za odmítnutou opravou stojí např. zapomenutý odchod z předchozího dne."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.den = date(2026, 9, 22)
        # Zapomenutý odchod: blok z 21. 9. uzavřený až 22. 9. ráno.
        self.predchozi = WorkSession.objects.create(
            employee=self.employee,
            zacatek=mistni(date(2026, 9, 21), 6, 39, 51),
            konec=mistni(self.den, 7, 59, 23),
        )
        self.session = WorkSession.objects.create(
            employee=self.employee,
            zacatek=mistni(self.den, 7, 59, 30),
            konec=mistni(self.den, 13, 14),
        )

    def test_oprava_zacatku_jmenuje_kolidujici_blok(self):
        form = WorkSessionOpravitForm(
            {"zacatek": "2026-09-22T07:30", "konec": "2026-09-22T13:14", "poznamka": ""},
            instance=self.session,
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.non_field_errors(),
            ["Tento časový blok se překrývá s blokem 21. 9. 6:39 – 22. 9. 7:59."],
        )

    def test_rucni_pridani_jmenuje_kolidujici_blok(self):
        form = WorkSessionRucneForm(
            {"zacatek": "2026-09-22T12:00", "konec": "2026-09-22T14:00", "poznamka": ""},
            employee=self.employee,
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.non_field_errors(), ["Tento časový blok se překrývá s blokem 22. 9. 7:59–13:14."]
        )

    def test_prekryv_pohybu_jmenuje_typ_a_cas(self):
        typ = TypPohybu.objects.create(nazev="Oběd", zkratka="OB")
        Pohyb.objects.create(
            work_session=self.session, typ=typ,
            zacatek=mistni(self.den, 10, 41), konec=mistni(self.den, 11, 34),
        )
        prekryvajici = Pohyb(
            work_session=self.session, typ=typ,
            zacatek=mistni(self.den, 11, 0), konec=mistni(self.den, 11, 45),
        )
        with self.assertRaises(ValidationError) as ctx:
            prekryvajici.full_clean()
        self.assertEqual(
            ctx.exception.messages,
            ["Tento pohyb se překrývá s pohybem Oběd 22. 9. 10:41–11:34 ve stejném bloku."],
        )


class ClockOutBlockedByOpenPohybTests(TestCase):
    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typ = TypPohybu.objects.create(
            nazev="Oběd", zkratka="OB", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        self.client = Client()
        self.client.force_login(self.employee.user)
        self.session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(hours=1),
        )

    def test_clock_out_odmitnut_pri_otevrenem_pohybu(self):
        Pohyb.objects.create(
            work_session=self.session, typ=self.typ, zacatek=timezone.now(),
        )
        self.client.post(reverse("timetracking:clock_out"))
        self.session.refresh_from_db()
        self.assertIsNone(self.session.konec)

    def test_clock_out_projde_bez_otevreneho_pohybu(self):
        self.client.post(reverse("timetracking:clock_out"))
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.konec)

    def test_start_pohyb_bez_typu_nespada(self):
        response = self.client.post(reverse("timetracking:start_pohyb"), {"typ_id": ""})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Pohyb.objects.filter(work_session=self.session).exists())

    def test_start_pohyb_s_neplatnym_typem_nespada(self):
        response = self.client.post(reverse("timetracking:start_pohyb"), {"typ_id": "abc"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Pohyb.objects.filter(work_session=self.session).exists())

    def test_uzavreni_bloku_s_otevrenym_pohybem_je_odmitnuto_na_urovni_modelu(self):
        pohyb = Pohyb.objects.create(
            work_session=self.session, typ=self.typ, zacatek=timezone.now(),
        )
        self.session.konec = timezone.now()
        with self.assertRaises(ValidationError):
            self.session.full_clean()
        pohyb.refresh_from_db()
        self.assertIsNone(pohyb.konec)


def _souhrn(datum, prescos, hrube=480):
    return WorkdaySummary(datum=datum, hrube_minuty=hrube, prescos_minuty=prescos)


class FormatMinutTests(SimpleTestCase):
    def test_absolutni_hodnota_bez_znamenka(self):
        for minuty, ocekavano in [
            (0, "0h 0min"), (59, "0h 59min"), (60, "1h 0min"), (61, "1h 1min"),
            (90, "1h 30min"), (-90, "1h 30min"), (-60, "1h 0min"), (-1, "0h 1min"),
        ]:
            with self.subTest(minuty=minuty):
                self.assertEqual(format_minut(minuty), ocekavano)

    def test_znamenko_jen_u_zaporne_bilance(self):
        self.assertEqual(format_minut(-90, se_znamenkem=True), "−1h 30min")
        self.assertEqual(format_minut(-1, se_znamenkem=True), "−0h 1min")
        self.assertEqual(format_minut(90, se_znamenkem=True), "1h 30min")
        self.assertEqual(format_minut(0, se_znamenkem=True), "0h 0min")

    def test_zaporna_hodnota_nikdy_nedava_zaporne_minuty(self):
        # regrese: -90 // 60 == -2 a -90 % 60 == 30 vedlo k "-2h 30min"
        self.assertNotIn("-2h", format_minut(-90, se_znamenkem=True))
        self.assertNotIn("-2h", format_minut(-90))


class DenniPrescasANedostatekTests(SimpleTestCase):
    def test_kladna_bilance_je_prescas(self):
        s = _souhrn(date(2026, 9, 7), 45)
        self.assertEqual((s.denni_prescas_minuty, s.denni_nedostatek_minuty), (45, 0))

    def test_zaporna_bilance_je_nedostatek(self):
        s = _souhrn(date(2026, 9, 8), -90)
        self.assertEqual((s.denni_prescas_minuty, s.denni_nedostatek_minuty), (0, 90))

    def test_den_presne_na_norme_nema_nic(self):
        s = _souhrn(date(2026, 9, 8), 0)
        self.assertEqual((s.denni_prescas_minuty, s.denni_nedostatek_minuty), (0, 0))

    def test_den_bez_uzavreneho_bloku_se_nezapocita(self):
        s = _souhrn(date(2026, 9, 9), -480, hrube=0)
        self.assertFalse(s.je_zapocitan)
        self.assertEqual((s.denni_prescas_minuty, s.denni_nedostatek_minuty), (0, 0))


class RozdeleniNaTydnyTests(SimpleTestCase):
    def test_tydenni_a_mesicni_soucty(self):
        souhrny = [
            _souhrn(date(2026, 9, 7), 45),
            _souhrn(date(2026, 9, 8), -90),
            _souhrn(date(2026, 9, 9), -480, hrube=0),  # jen otevřený blok
            _souhrn(date(2026, 9, 10), -30),
        ]
        tydny = rozdel_na_tydny(souhrny, 2026, 9)
        self.assertEqual(len(tydny), 1)
        tyden = tydny[0]
        self.assertEqual((tyden.cislo, tyden.od, tyden.do), (37, date(2026, 9, 7), date(2026, 9, 13)))
        self.assertEqual((tyden.bilance.prescas, tyden.bilance.nedostatek, tyden.bilance.bilance), (45, 120, -75))
        celkem = secti(souhrny)
        self.assertEqual((celkem.prescas, celkem.nedostatek, celkem.bilance), (45, 120, -75))
        self.assertEqual(format_minut(celkem.bilance, se_znamenkem=True), "−1h 15min")

    def test_tyden_zasahujici_do_sousedniho_mesice_je_orezany(self):
        # 1. 9. 2026 je úterý ISO týdne 36 (pondělí 31. 8.); 30. 9. je středa týdne 40 (do 4. 10.)
        souhrny = [_souhrn(date(2026, 9, 1), 10), _souhrn(date(2026, 9, 30), -20)]
        prvni, posledni = rozdel_na_tydny(souhrny, 2026, 9)
        self.assertEqual((prvni.cislo, prvni.od, prvni.do), (36, date(2026, 9, 1), date(2026, 9, 6)))
        self.assertEqual((posledni.cislo, posledni.od, posledni.do), (40, date(2026, 9, 28), date(2026, 9, 30)))

    def test_iso_tyden_pres_hranici_roku(self):
        # ISO týden 1/2026 začíná v pondělí 29. 12. 2025
        (tyden,) = rozdel_na_tydny([_souhrn(date(2026, 1, 1), 5)], 2026, 1)
        self.assertEqual((tyden.cislo, tyden.od, tyden.do), (1, date(2026, 1, 1), date(2026, 1, 4)))

    def test_prosinec_konci_31_12(self):
        (tyden,) = rozdel_na_tydny([_souhrn(date(2026, 12, 31), 5)], 2026, 12)
        self.assertEqual(tyden.do, date(2026, 12, 31))

    def test_mesic_bez_zaznamu(self):
        self.assertEqual(rozdel_na_tydny([], 2026, 9), [])
        self.assertEqual((secti([]).prescas, secti([]).nedostatek), (0, 0))

    def test_zamestnanec_jen_s_nedostatkem(self):
        celkem = secti([_souhrn(date(2026, 9, 7), -30), _souhrn(date(2026, 9, 8), -60)])
        self.assertEqual((celkem.prescas, celkem.nedostatek, celkem.bilance), (0, 90, -90))


class PrehledMesiceViewTests(TestCase):
    """Issue #34 — Výkaz ukazuje přesčas a nedostatek zvlášť, se souhrny po týdnech."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.client = Client()
        self.client.force_login(self.employee.user)
        # Po 7.9. (+45), Út 8.9. (-90), rozpracovaný den 9.9. (bez uzavřeného bloku), Čt 10.9. (-30)
        WorkdaySummary.objects.create(
            employee=self.employee, datum=date(2026, 9, 7),
            hrube_minuty=525, odpracovane_minuty=525, prescos_minuty=45,
        )
        WorkdaySummary.objects.create(
            employee=self.employee, datum=date(2026, 9, 8),
            hrube_minuty=390, odpracovane_minuty=390, prescos_minuty=-90,
        )
        WorkdaySummary.objects.create(
            employee=self.employee, datum=date(2026, 9, 9),
            hrube_minuty=0, odpracovane_minuty=0, prescos_minuty=-480,
        )
        WorkdaySummary.objects.create(
            employee=self.employee, datum=date(2026, 9, 10),
            hrube_minuty=450, odpracovane_minuty=450, prescos_minuty=-30,
        )

    def test_tydenni_a_mesicni_souhrny_a_zadne_zaporne_hodiny(self):
        response = self.client.get(reverse("timetracking:prehled_mesice"), {"rok": 2026, "mesic": 9})
        self.assertEqual(response.status_code, 200)

        (tyden,) = response.context["tydny"]
        self.assertEqual(tyden.cislo, 37)
        self.assertEqual((tyden.bilance.prescas, tyden.bilance.nedostatek), (45, 120))

        celkem = response.context["celkem"]
        self.assertEqual((celkem.prescas, celkem.nedostatek, celkem.bilance), (45, 120, -75))

        obsah = response.content.decode("utf-8")
        self.assertNotIn("-2h", obsah)
        self.assertNotIn("-1h", obsah)
        self.assertIn("Týden 37", obsah)
        self.assertIn("Bilance", obsah)

    def test_rozpracovany_den_nema_prescas_ani_nedostatek(self):
        response = self.client.get(reverse("timetracking:prehled_mesice"), {"rok": 2026, "mesic": 9})
        (tyden,) = response.context["tydny"]
        rozpracovany = next(s for s in tyden.souhrny if s.datum == date(2026, 9, 9))
        self.assertFalse(rozpracovany.je_zapocitan)
        self.assertEqual((rozpracovany.denni_prescas_minuty, rozpracovany.denni_nedostatek_minuty), (0, 0))

    def test_mesic_celkem_radek_na_konci_tabulky(self):
        # Issue #63 — tabulka končí souhrnným řádkem za celý měsíc, ne jen
        # kartami nahoře. Bilance celkem = 45 - 120 = -75 min = "−1h 15min".
        response = self.client.get(reverse("timetracking:prehled_mesice"), {"rok": 2026, "mesic": 9})
        obsah = response.content.decode("utf-8")
        # Stejná čísla jsou i v kartách nahoře — kontroluje se proto obsah řádku samotného.
        radek = re.search(r"<tr[^>]*>\s*<td>Měsíc celkem</td>(.*?)</tr>", obsah, re.S)
        self.assertIsNotNone(radek)
        bunky = re.findall(r"<td>(.*?)</td>", radek.group(1), re.S)
        self.assertEqual(
            [b.strip() for b in bunky],
            ["22h 45min", "0h 45min", "2h 0min", "Bilance: −1h 15min", ""],  # 525+390+0+450 min odpracováno; poslední = sloupec Nepřítomnost
        )
        self.assertNotIn("-1h 15min", obsah)  # skutečné znaménko "−", ne pomlčka

    def test_prazdny_mesic_nezobrazuje_radek_mesic_celkem(self):
        response = self.client.get(reverse("timetracking:prehled_mesice"), {"rok": 2026, "mesic": 10})
        self.assertEqual(response.context["tydny"], [])
        obsah = response.content.decode("utf-8")
        self.assertNotIn("Měsíc celkem", obsah)
        self.assertIn("Žádné záznamy.", obsah)


class DashboardOtevrenyBlokTests(TestCase):
    """Issue #34 — den jen s otevřeným blokem se na dashboardu neukazuje jako nedostatek."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.client = Client()
        self.client.force_login(self.employee.user)
        self.dnes = timezone.localdate()
        WorkdaySummary.objects.create(
            employee=self.employee, datum=self.dnes,
            hrube_minuty=0, odpracovane_minuty=0, prescos_minuty=-480,
        )

    def test_dnesni_karta_ukazuje_pomlcku_misto_zaporneho_nedostatku(self):
        response = self.client.get(reverse("timetracking:dashboard"))
        self.assertEqual(response.status_code, 200)
        obsah = response.content.decode("utf-8")
        self.assertNotIn("8h 0min", obsah)
        self.assertNotIn("text-danger", obsah)


class DashboardSvatekZvyrazneniTests(TestCase):
    """Issue #36 — svátek v tabulce posledních záznamů musí řádek zešednout (byl typo je_saint)."""

    def test_svatek_ma_tridu_table_secondary(self):
        employee = vytvor_zamestnance()
        client = Client()
        client.force_login(employee.user)
        WorkdaySummary.objects.create(
            employee=employee, datum=timezone.localdate() - timedelta(days=1),
            hrube_minuty=0, odpracovane_minuty=0, prescos_minuty=0,
            je_svatek=True, je_vikend=False,
        )
        response = client.get(reverse("timetracking:dashboard"))
        self.assertContains(response, 'class="table-secondary"')


class OdpracovanoFormatovaniTests(TestCase):
    """Odpracováno musí ukazovat hodiny a minuty ("Xh Ymin"), ne zbytky ladicího kódu
    jako "8h 470" (widthratio zaokrouhlené hodiny + syrové minuty vedle sebe)."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.client = Client()
        self.client.force_login(self.employee.user)
        self.dnes = timezone.localdate()
        WorkdaySummary.objects.create(
            employee=self.employee, datum=self.dnes,
            hrube_minuty=470, odpracovane_minuty=470, prescos_minuty=-10,
        )
        WorkdaySummary.objects.create(
            employee=self.employee, datum=self.dnes - timedelta(days=1),
            hrube_minuty=470, odpracovane_minuty=470, prescos_minuty=-10,
        )

    def test_dashboard_ukazuje_hodiny_a_minuty_ne_zbytky_ladiciho_kodu(self):
        response = self.client.get(reverse("timetracking:dashboard"))
        obsah = response.content.decode("utf-8")
        self.assertIn("7h 50min", obsah)
        self.assertNotIn("8h 470", obsah)
        self.assertNotIn("470</td>", obsah)

    def test_vykaz_ukazuje_hodiny_a_minuty(self):
        response = self.client.get(
            reverse("timetracking:prehled_mesice"),
            {"rok": self.dnes.year, "mesic": self.dnes.month},
        )
        obsah = response.content.decode("utf-8")
        self.assertIn("7h 50min", obsah)
        self.assertNotIn("8h 470", obsah)


class CasAkciDochazkyTests(TestCase):
    """Issue #39 — Příchod/Odchod/Start/Návrat z pohybu jdou zaznamenat na dřívější
    (dnešní) čas přes nepovinné pole 'cas', s výchozím chováním beze změny."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typ = TypPohybu.objects.create(
            nazev="Oběd", zkratka="OB", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        self.client = Client()
        self.client.force_login(self.employee.user)

    @staticmethod
    def _cas_pred(minuty):
        """Vrátí (řetězec 'HH:MM' pro POST, očekávaný aware datetime). Očekávaný čas
        je oříznutý na celé minuty stejně jako to udělá server (strptime("%H:%M") dá
        time() bez vteřin) — srovnání pak jde na assertEqual, ne na assertAlmostEqual
        s rizikem flaky testu z oříznutí vteřin + latence mezi voláním a assertem."""
        cil = timezone.localtime(timezone.now() - timedelta(minutes=minuty))
        oriznuto = cil.replace(second=0, microsecond=0)
        return oriznuto.strftime("%H:%M"), oriznuto

    def test_clock_in_bez_cas_pouzije_ted(self):
        pred = timezone.now()
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        self.assertGreaterEqual(session.zacatek, pred)

    def test_skryte_pole_cas_nema_predvyplnenou_hodnotu(self):
        """Regrese: pole s časem nesmí mít server-side předvyplněnou hodnotu (např.
        {% now %}) — i skryté (d-none) pole se s formulářem vždy odešle, takže by
        obyčejné kliknutí na akci potichu poslalo čas z načtení stránky místo 'teď'.
        Hledá <input …> tagy s name="cas" bez ohledu na pořadí atributů, aby test
        nebyl závislý na přesném znění řádku v šabloně."""
        response = self.client.get(reverse("timetracking:dashboard"))
        obsah = response.content.decode("utf-8")
        cas_inputy = re.findall(r"<input\b[^>]*\bname=\"cas\"[^>]*>", obsah)
        self.assertTrue(cas_inputy, "V dashboardu chybí pole <input name=\"cas\">.")
        for tag in cas_inputy:
            self.assertNotIn("value=", tag)

    def test_clock_in_s_cas_pouzije_zvoleny_cas(self):
        cas_str, ocekavano = self._cas_pred(30)
        self.client.post(reverse("timetracking:clock_in"), {"cas": cas_str})
        session = WorkSession.objects.get(employee=self.employee)
        self.assertEqual(session.zacatek, ocekavano)

    def test_clock_in_s_neplatnym_casem_nic_nevytvori(self):
        response = self.client.post(
            reverse("timetracking:clock_in"), {"cas": "nesmysl"}, follow=True
        )
        self.assertFalse(WorkSession.objects.filter(employee=self.employee).exists())
        self.assertContains(response, "Neplatný čas.", status_code=200)

    def test_clock_in_s_budoucim_casem_je_odmitnut(self):
        cas_v_budoucnosti = timezone.localtime(
            timezone.now() + timedelta(minutes=30)
        ).strftime("%H:%M")
        response = self.client.post(
            reverse("timetracking:clock_in"), {"cas": cas_v_budoucnosti}, follow=True
        )
        self.assertFalse(WorkSession.objects.filter(employee=self.employee).exists())
        self.assertContains(response, "Čas nemůže být v budoucnosti.", status_code=200)

    def test_clock_in_s_prekryvajicim_casem_zahlasi_chybu_neni_500(self):
        WorkSession.objects.create(
            employee=self.employee,
            zacatek=timezone.now() - timedelta(hours=2),
            konec=timezone.now() - timedelta(minutes=10),
        )
        cas_str, _ = self._cas_pred(60)
        response = self.client.post(
            reverse("timetracking:clock_in"), {"cas": cas_str}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(WorkSession.objects.filter(employee=self.employee).count(), 1)
        response = self.client.get(response.url)
        self.assertContains(response, "překrývá")

    def test_clock_out_s_casem_pred_zacatkem_zahlasi_chybu(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(minutes=10),
        )
        cas_str, _ = self._cas_pred(20)
        response = self.client.post(
            reverse("timetracking:clock_out"), {"cas": cas_str}
        )
        session.refresh_from_db()
        self.assertIsNone(session.konec)
        response = self.client.get(response.url)
        self.assertContains(response, "Konec musí být po začátku.")

    def test_clock_out_s_platnym_casem_ho_pouzije(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(hours=1),
        )
        cas_str, ocekavano = self._cas_pred(10)
        self.client.post(reverse("timetracking:clock_out"), {"cas": cas_str})
        session.refresh_from_db()
        self.assertEqual(session.konec, ocekavano)

    def test_clock_out_s_casem_pred_koncem_uz_uzavreneho_pohybu_zahlasi_chybu(self):
        """Odchod nesmí zkrátit blok pod konec pohybu, který v něm už platně proběhl
        (jinak by WorkdaySummary.prepocitej() počítal nesmyslné/záporné odpracované minuty)."""
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(hours=2),
        )
        Pohyb.objects.create(
            work_session=session, typ=self.typ,
            zacatek=timezone.now() - timedelta(minutes=40),
            konec=timezone.now() - timedelta(minutes=20),
        )
        cas_str, _ = self._cas_pred(30)  # 30 min zpátky, tj. před koncem pohybu (20 min zpátky)
        response = self.client.post(reverse("timetracking:clock_out"), {"cas": cas_str})
        session.refresh_from_db()
        self.assertIsNone(session.konec)
        response = self.client.get(response.url)
        self.assertContains(response, "Konec bloku nemůže být dřív, než skončil pohyb, který v něm proběhl.")

    def test_clock_out_bez_cas_funguje_i_pro_blok_ktery_nezacal_dnes(self):
        """Regrese: kontrola shodného dne se smí týkat jen výslovně zadaného času —
        obyčejné jednoklikové Odchod (bez 'Změnit čas') musí fungovat i pro session
        otevřenou před dneškem (typicky přes půlnoc), stejně jako dosud."""
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(days=2),
        )
        self.client.post(reverse("timetracking:clock_out"))
        session.refresh_from_db()
        self.assertIsNotNone(session.konec)

    def test_return_pohyb_bez_cas_funguje_i_pro_pohyb_ktery_nezacal_dnes(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(days=2),
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=self.typ, zacatek=timezone.now() - timedelta(days=2),
        )
        self.client.post(reverse("timetracking:return_pohyb"))
        pohyb.refresh_from_db()
        self.assertIsNotNone(pohyb.konec)

    def test_clock_out_s_casem_pro_blok_ktery_nezacal_dnes_zahlasi_chybu(self):
        """Pole nese jen čas, ne datum — pro blok otevřený před dneškem (např. zapomenutý
        odchod z minulého dne, viz close_open_sessions) by se jinak konec tiše datoval
        na dnešek, místo aby uživatele nasměroval na Opravit záznam."""
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(days=2),
        )
        cas_str, _ = self._cas_pred(30)
        response = self.client.post(reverse("timetracking:clock_out"), {"cas": cas_str})
        session.refresh_from_db()
        self.assertIsNone(session.konec)
        response = self.client.get(response.url)
        self.assertContains(response, "Opravit záznam")

    def test_return_pohyb_s_casem_pro_pohyb_ktery_nezacal_dnes_zahlasi_chybu(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(days=2),
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=self.typ, zacatek=timezone.now() - timedelta(days=2),
        )
        cas_str, _ = self._cas_pred(30)
        response = self.client.post(reverse("timetracking:return_pohyb"), {"cas": cas_str})
        pohyb.refresh_from_db()
        self.assertIsNone(pohyb.konec)
        response = self.client.get(response.url)
        self.assertContains(response, "Doplnit pohyb")

    def test_start_pohyb_s_platnym_casem_ho_pouzije(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(hours=1),
        )
        cas_str, ocekavano = self._cas_pred(5)
        self.client.post(
            reverse("timetracking:start_pohyb"),
            {"typ_id": self.typ.pk, "cas": cas_str},
        )
        pohyb = Pohyb.objects.get(work_session=session)
        self.assertEqual(pohyb.zacatek, ocekavano)

    def test_start_pohyb_s_casem_pred_zacatkem_bloku_zahlasi_chybu_neni_500(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(minutes=5),
        )
        cas_str, _ = self._cas_pred(30)
        response = self.client.post(
            reverse("timetracking:start_pohyb"),
            {"typ_id": self.typ.pk, "cas": cas_str},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Pohyb.objects.filter(work_session=session).exists())
        response = self.client.get(response.url)
        self.assertContains(response, "nemůže začít před začátkem pracovního bloku")

    def test_return_pohyb_s_platnym_casem_ho_pouzije(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(hours=1),
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=self.typ, zacatek=timezone.now() - timedelta(minutes=20),
        )
        cas_str, ocekavano = self._cas_pred(5)
        self.client.post(reverse("timetracking:return_pohyb"), {"cas": cas_str})
        pohyb.refresh_from_db()
        self.assertEqual(pohyb.konec, ocekavano)

    def test_return_pohyb_s_casem_pred_zacatkem_pohybu_zahlasi_chybu_neni_500(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=timezone.now() - timedelta(hours=1),
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=self.typ, zacatek=timezone.now() - timedelta(minutes=20),
        )
        cas_str, _ = self._cas_pred(30)
        response = self.client.post(
            reverse("timetracking:return_pohyb"), {"cas": cas_str}
        )
        self.assertEqual(response.status_code, 302)
        pohyb.refresh_from_db()
        self.assertIsNone(pohyb.konec)
        response = self.client.get(response.url)
        self.assertContains(response, "Konec pohybu musí být po jeho začátku.")


class StejnaMinutaJakoNavazujiciZaznamTests(TestCase):
    """Bug: rychlé akce (Odchod/Start pohybu/Návrat) zamítaly platný zápis, když
    uživatel přes 'Změnit čas' zadal stejnou minutu, ve které vznikl navazující
    záznam (ten má z timezone.now() plnou přesnost na mikrosekundy, kdežto pole
    'cas' nese jen HH:MM) — minutové oříznutí pak vypadalo jako čas těsně PŘED
    ním a WorkSession/Pohyb.clean() to zamítly jako neplatné pořadí."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typ = TypPohybu.objects.create(
            nazev="Oběd", zkratka="OB", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        self.client = Client()
        self.client.force_login(self.employee.user)

    def test_odchod_se_stejnym_zadanym_casem_jako_prichod_projde(self):
        """Přísnější varianta: i Příchod byl zadán přes 'cas' (tedy má stejné
        minutové oříznutí jako Odchod) — časy jsou pak přesně stejné, ne jen
        ve stejné minutě, takže dorovnání musí zabrat i na '<=', ne jen '<'."""
        cas_str = timezone.localtime(timezone.now()).strftime("%H:%M")
        self.client.post(reverse("timetracking:clock_in"), {"cas": cas_str})
        session = WorkSession.objects.get(employee=self.employee)
        self.assertEqual(session.zacatek.second, 0)
        self.client.post(reverse("timetracking:clock_out"), {"cas": cas_str})
        session.refresh_from_db()
        self.assertIsNotNone(session.konec)
        self.assertGreater(session.konec, session.zacatek)

    def test_odchod_ve_stejne_minute_jako_prichod_projde(self):
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        cas_str = timezone.localtime(session.zacatek).strftime("%H:%M")
        self.client.post(reverse("timetracking:clock_out"), {"cas": cas_str})
        session.refresh_from_db()
        self.assertIsNotNone(session.konec)
        self.assertGreater(session.konec, session.zacatek)

    def test_odchod_5_minut_pred_prichodem_je_odmitnut(self):
        """Regrese naopak: dorovnání na stejnou minutu nesmí rozvolnit kontrolu
        pro čas, který je opravdu (o víc než minutu) dřív."""
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        drivejsi = (timezone.localtime(session.zacatek) - timedelta(minutes=5)).strftime("%H:%M")
        response = self.client.post(
            reverse("timetracking:clock_out"), {"cas": drivejsi}, follow=True
        )
        session.refresh_from_db()
        self.assertIsNone(session.konec)
        self.assertContains(response, "Konec musí být po začátku.")

    def test_start_pohybu_ve_stejne_minute_jako_prichod_projde(self):
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        cas_str = timezone.localtime(session.zacatek).strftime("%H:%M")
        self.client.post(
            reverse("timetracking:start_pohyb"), {"typ_id": self.typ.pk, "cas": cas_str}
        )
        self.assertTrue(
            Pohyb.objects.filter(work_session=session, konec__isnull=True).exists()
        )

    def test_navrat_ve_stejne_minute_jako_start_pohybu_projde(self):
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        self.client.post(
            reverse("timetracking:start_pohyb"),
            {"typ_id": self.typ.pk, "cas": timezone.localtime(session.zacatek).strftime("%H:%M")},
        )
        pohyb = Pohyb.objects.get(work_session=session)
        cas_str = timezone.localtime(pohyb.zacatek).strftime("%H:%M")
        self.client.post(reverse("timetracking:return_pohyb"), {"cas": cas_str})
        pohyb.refresh_from_db()
        self.assertIsNotNone(pohyb.konec)
        self.assertGreater(pohyb.konec, pohyb.zacatek)

    def test_odchod_ve_stejne_minute_jako_navrat_z_pohybu_projde(self):
        """Kryje i druhou (méně přímou) cestu ke stejné chybě — WorkSession.clean()
        porovnává Odchod i s koncem posledního pohybu v bloku, ne jen s příchodem."""
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        self.client.post(
            reverse("timetracking:start_pohyb"),
            {"typ_id": self.typ.pk, "cas": timezone.localtime(session.zacatek).strftime("%H:%M")},
        )
        pohyb = Pohyb.objects.get(work_session=session)
        self.client.post(
            reverse("timetracking:return_pohyb"),
            {"cas": timezone.localtime(pohyb.zacatek).strftime("%H:%M")},
        )
        pohyb.refresh_from_db()
        cas_str = timezone.localtime(pohyb.konec).strftime("%H:%M")
        self.client.post(reverse("timetracking:clock_out"), {"cas": cas_str})
        session.refresh_from_db()
        self.assertIsNotNone(session.konec)
        self.assertGreaterEqual(session.konec, pohyb.konec)

    def test_druhy_pohyb_ve_stejne_minute_jako_konec_prvniho_projde(self):
        """Kryje třetí cestu ke stejné chybě — Pohyb.clean() u druhého pohybu ve
        stejném bloku kontroluje překryv s koncem toho předchozího, ne jen se
        začátkem bloku."""
        self.client.post(reverse("timetracking:clock_in"))
        session = WorkSession.objects.get(employee=self.employee)
        self.client.post(
            reverse("timetracking:start_pohyb"),
            {"typ_id": self.typ.pk, "cas": timezone.localtime(session.zacatek).strftime("%H:%M")},
        )
        prvni_pohyb = Pohyb.objects.get(work_session=session)
        self.client.post(
            reverse("timetracking:return_pohyb"),
            {"cas": timezone.localtime(prvni_pohyb.zacatek).strftime("%H:%M")},
        )
        prvni_pohyb.refresh_from_db()
        cas_str = timezone.localtime(prvni_pohyb.konec).strftime("%H:%M")
        self.client.post(
            reverse("timetracking:start_pohyb"), {"typ_id": self.typ.pk, "cas": cas_str}
        )
        druhy_pohyb = Pohyb.objects.filter(
            work_session=session, konec__isnull=True
        ).exclude(pk=prvni_pohyb.pk).first()
        self.assertIsNotNone(druhy_pohyb)
        self.assertGreater(druhy_pohyb.zacatek, prvni_pohyb.konec)


class MistniCasOpravFormularuAStrTests(TestCase):
    """Issue #41 — WorkSessionOpravitForm/PohybRucneForm i WorkSession/Pohyb.__str__
    musí zobrazovat skutečný lokální (Europe/Prague) čas, ne uložený UTC bez
    konverze. Kryje zimní (CET, +1h) i letní (CEST, +2h) offset, aby oprava
    nebyla nahodile natvrdo napsaná jen pro jeden z nich."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typ = TypPohybu.objects.create(
            nazev="Oběd", zkratka="OB", zapocitani_pruzna=TypPohybu.Zapocitani.NE,
        )
        # 12:00 UTC v lednu = 13:00 CET (+1h), v červnu = 14:00 CEST (+2h).
        self.zacatek_cet_utc = datetime(2026, 1, 15, 12, 0, tzinfo=dt_timezone.utc)
        self.konec_cet_utc = datetime(2026, 1, 15, 14, 30, tzinfo=dt_timezone.utc)
        self.zacatek_cest_utc = datetime(2026, 6, 15, 12, 0, tzinfo=dt_timezone.utc)
        self.konec_cest_utc = datetime(2026, 6, 15, 14, 30, tzinfo=dt_timezone.utc)

    def test_oprava_formular_predvyplni_mistni_cas_cet(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek_cet_utc, konec=self.konec_cet_utc,
        )
        form = WorkSessionOpravitForm(instance=session)
        self.assertEqual(form.initial["zacatek"], "2026-01-15T13:00")
        self.assertEqual(form.initial["konec"], "2026-01-15T15:30")

    def test_oprava_formular_predvyplni_mistni_cas_cest(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek_cest_utc, konec=self.konec_cest_utc,
        )
        form = WorkSessionOpravitForm(instance=session)
        self.assertEqual(form.initial["zacatek"], "2026-06-15T14:00")
        self.assertEqual(form.initial["konec"], "2026-06-15T16:30")

    def test_oprava_formular_beze_zmeny_neposune_ulozeny_cas(self):
        """Regrese: pokud uživatel formulář jen znovu odešle beze změny předvyplněných
        polí, uložený UTC čas se nesmí posunout o časový offset."""
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek_cet_utc, konec=self.konec_cet_utc,
        )
        form = WorkSessionOpravitForm(instance=session)
        data = {
            "zacatek": form.initial["zacatek"],
            "konec": form.initial["konec"],
            "poznamka": "",
        }
        znovu_odeslany = WorkSessionOpravitForm(data=data, instance=session)
        self.assertTrue(znovu_odeslany.is_valid(), znovu_odeslany.errors)
        ulozeny = znovu_odeslany.save()
        self.assertEqual(ulozeny.zacatek, self.zacatek_cet_utc)
        self.assertEqual(ulozeny.konec, self.konec_cet_utc)

    def test_pohyb_rucne_form_predvyplni_mistni_cas(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek_cest_utc,
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=self.typ,
            zacatek=self.zacatek_cest_utc, konec=self.konec_cest_utc,
        )
        form = PohybRucneForm(instance=pohyb, employee=self.employee)
        self.assertEqual(form.initial["zacatek"], "2026-06-15T14:00")
        self.assertEqual(form.initial["konec"], "2026-06-15T16:30")

    def test_worksession_str_pouziva_mistni_cas_cet(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek_cet_utc, konec=self.konec_cet_utc,
        )
        self.assertIn("15.01.2026 13:00 – 15:30", str(session))

    def test_pohyb_str_pouziva_mistni_cas_cest(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self.zacatek_cest_utc,
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=self.typ,
            zacatek=self.zacatek_cest_utc, konec=self.konec_cest_utc,
        )
        self.assertIn("15.06.2026 14:00 – 16:30", str(pohyb))


class ScheduleCloseOpenSessionsTests(TestCase):
    """Issue #49 — close_open_sessions je zaregistrovaný jako nightly Celery Beat
    úloha (migrace 0006) a jeho task obal skutečně volá management příkaz."""

    def test_periodictask_je_zaregistrovana_migraci(self):
        """Migrace 0006 se aplikuje i na testovací DB (Django migruje testovací
        DB od nuly), takže úloha tu musí existovat bez jakéhokoliv setUp."""
        ulohy = PeriodicTask.objects.filter(task="timetracking.tasks.close_open_sessions")
        self.assertEqual(ulohy.count(), 1)
        uloha = ulohy.get()
        self.assertTrue(uloha.enabled)
        self.assertEqual(uloha.crontab.hour, "2")
        self.assertEqual(uloha.crontab.minute, "0")
        self.assertEqual(uloha.crontab.timezone.key, "Europe/Prague")

    def test_task_oznaci_stary_otevreny_blok(self):
        employee = vytvor_zamestnance()
        stara_session = WorkSession.objects.create(
            employee=employee, zacatek=timezone.now() - timedelta(hours=20),
        )
        close_open_sessions_task()  # přímé volání, ne .delay() — bez brokeru
        stara_session.refresh_from_db()
        self.assertTrue(stara_session.poznamka.startswith("[AUTOMATICKY]"))
        self.assertFalse(stara_session.opraveno)

    def test_task_neoznaci_cerstvy_otevreny_blok(self):
        employee = vytvor_zamestnance()
        cerstva_session = WorkSession.objects.create(
            employee=employee, zacatek=timezone.now() - timedelta(hours=1),
        )
        close_open_sessions_task()
        cerstva_session.refresh_from_db()
        self.assertEqual(cerstva_session.poznamka, "")


class CloseOpenSessionsOznaceniTests(TestCase):
    """Issue #55 — close_open_sessions vypisuje místní (ne UTC) čas a stejný
    neopravený záznam neoznačuje znovu při každém dalším běhu."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typ = TypPohybu.objects.create(nazev="Oběd", zkratka="OB")
        self.session = WorkSession.objects.create(
            employee=self.employee,
            zacatek=(timezone.now() - timedelta(hours=20)).replace(second=0, microsecond=0),
            poznamka="vlastní poznámka",
        )

    @staticmethod
    def _spust():
        out = StringIO()
        call_command("close_open_sessions", stdout=out)
        return out.getvalue()

    def test_druhy_beh_session_neoznaci_znovu(self):
        self._spust()
        self._spust()
        self.session.refresh_from_db()
        self.assertEqual(self.session.poznamka.count("[AUTOMATICKY]"), 1)
        self.assertTrue(self.session.poznamka.endswith("vlastní poznámka"))

    def test_druhy_beh_pohyb_neoznaci_znovu(self):
        pohyb = Pohyb.objects.create(
            work_session=self.session, typ=self.typ,
            zacatek=self.session.zacatek + timedelta(hours=1),
        )
        self._spust()
        self._spust()
        pohyb.refresh_from_db()
        self.assertEqual(pohyb.poznamka.count("[AUTOMATICKY]"), 1)

    def test_druhy_beh_vypise_drive_oznacenou_session_jako_cekajici(self):
        self._spust()
        vystup = self._spust()
        self.assertIn("stále čeká na opravu", vystup)
        self.assertIn("Žádné nové otevřené sessions k označení.", vystup)

    def test_vypis_pouziva_mistni_cas_ne_utc(self):
        vystup = self._spust()
        mistni = timezone.localtime(self.session.zacatek).strftime("%d.%m.%Y %H:%M")
        utc = self.session.zacatek.astimezone(dt_timezone.utc).strftime("%d.%m.%Y %H:%M")
        self.assertIn(mistni, vystup)
        self.assertNotIn(utc, vystup)


class OpravaZapomenutehoOdchoduTests(TestCase):
    """Issue #57 — otevřené bloky/pohyby z předchozích dnů jsou vidět a opravitelné
    z přehledu, výkazu a přehledu Odbor; opravovat smí vlastník, is_staff a vedoucí
    v rozsahu spravovani_zamestnanci()."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        oddeleni = self.employee.oddeleni
        self.kolega = self._zamestnanec_v(oddeleni, "kolega@example.com", "0002")
        self.vedouci = self._zamestnanec_v(oddeleni, "vedouci@example.com", "0003")
        self.vedouci.funkce = Funkce.objects.get(kod=Funkce.VEDOUCI_ODDELENI)
        self.vedouci.save()
        self.cizi_vedouci = vytvor_zamestnance("cizi@example.com", "0004")
        self.cizi_vedouci.funkce = Funkce.objects.get(kod=Funkce.VEDOUCI_ODDELENI)
        self.cizi_vedouci.save()

        self.vcera = timezone.localdate() - timedelta(days=1)
        self.typ = TypPohybu.objects.create(nazev="Oběd", zkratka="OB")
        self.stary = WorkSession.objects.create(
            employee=self.employee, zacatek=self._cas(self.vcera, 10, 0),
            poznamka=ZNACKA_SESSION + "moje poznámka",
        )

    def _zamestnanec_v(self, oddeleni, email, osobni_cislo):
        user = User.objects.create_user(username=email, email=email, password="x",
                                        first_name="T", last_name=osobni_cislo)
        return Employee.objects.create(user=user, osobni_cislo=osobni_cislo, oddeleni=oddeleni,
                                       typ_uvazku=self.employee.typ_uvazku,
                                       datum_nastupu=timezone.localdate())

    @staticmethod
    def _cas(datum, hodina, minuta):
        return timezone.make_aware(datetime.combine(datum, time(hodina, minuta)))

    def _klient(self, employee):
        c = Client()
        c.force_login(employee.user)
        return c

    def _url_opravy(self):
        return reverse("timetracking:opravit_session", args=[self.stary.pk])

    # --- výběr záznamů ---

    def test_k_oprave_jen_otevrene_z_predchozich_dnu(self):
        WorkSession.objects.create(employee=self.kolega, zacatek=timezone.now() - timedelta(hours=1))
        WorkSession.objects.create(
            employee=self.kolega, zacatek=self._cas(self.vcera, 8, 0), konec=self._cas(self.vcera, 9, 0),
        )
        pohyb = Pohyb.objects.create(work_session=self.stary, typ=self.typ, zacatek=self._cas(self.vcera, 11, 0))
        zaznamy = zaznamy_k_oprave([self.employee, self.kolega])
        self.assertEqual([z["url"] for z in zaznamy], [
            self._url_opravy(), reverse("timetracking:opravit_pohyb", args=[pohyb.pk]),
        ])
        self.assertTrue(zaznamy[0]["oznaceno"])

    # --- přehled ---

    def test_prehled_stary_blok_nabidne_opravu_a_skryje_odchod(self):
        obsah = self._klient(self.employee).get(reverse("timetracking:dashboard")).content.decode()
        self.assertIn("Zapomenutý odchod", obsah)
        self.assertIn(self._url_opravy(), obsah)
        self.assertIn(f"{self.vcera.day}. {self.vcera.month}. {self.vcera.year}", obsah)
        self.assertNotIn(reverse("timetracking:clock_out"), obsah)
        self.assertNotIn(reverse("timetracking:start_pohyb"), obsah)

    def test_prehled_stary_blok_s_otevrenym_pohybem_odkaze_na_opravu_pohybu(self):
        pohyb = Pohyb.objects.create(work_session=self.stary, typ=self.typ, zacatek=self._cas(self.vcera, 11, 0))
        obsah = self._klient(self.employee).get(reverse("timetracking:dashboard")).content.decode()
        self.assertIn(reverse("timetracking:opravit_pohyb", args=[pohyb.pk]), obsah)
        self.assertNotIn(reverse("timetracking:return_pohyb"), obsah)

    def test_prehled_dnesni_blok_beze_zmeny(self):
        WorkSession.objects.create(employee=self.kolega, zacatek=timezone.now() - timedelta(minutes=30))
        obsah = self._klient(self.kolega).get(reverse("timetracking:dashboard")).content.decode()
        self.assertIn(reverse("timetracking:clock_out"), obsah)
        self.assertNotIn("Zapomenutý odchod", obsah)

    # --- výkaz a Odbor ---

    def test_vykaz_zobrazi_sekci_jen_kdyz_je_co_opravit(self):
        obsah = self._klient(self.employee).get(reverse("timetracking:prehled_mesice")).content.decode()
        self.assertIn("Záznamy k opravě", obsah)
        self.assertIn(self._url_opravy(), obsah)
        obsah_kolegy = self._klient(self.kolega).get(reverse("timetracking:prehled_mesice")).content.decode()
        self.assertNotIn("Záznamy k opravě", obsah_kolegy)

    def test_odbor_ukaze_zaznamy_jen_v_rozsahu_spravy(self):
        url = reverse("reports:prehled_tymu")
        self.assertIn(self._url_opravy(), self._klient(self.vedouci).get(url).content.decode())
        self.assertNotIn(self._url_opravy(), self._klient(self.cizi_vedouci).get(url).content.decode())
        self.assertNotIn("Záznamy k opravě v týmu", self._klient(self.kolega).get(url).content.decode())

    # --- oprávnění ---

    def test_opravneni_k_oprave_bloku(self):
        self.assertEqual(self._klient(self.employee).get(self._url_opravy()).status_code, 200)
        self.assertEqual(self._klient(self.vedouci).get(self._url_opravy()).status_code, 200)
        self.assertEqual(self._klient(self.kolega).get(self._url_opravy()).status_code, 403)
        self.assertEqual(self._klient(self.cizi_vedouci).get(self._url_opravy()).status_code, 403)

    def test_opravneni_k_oprave_pohybu(self):
        pohyb = Pohyb.objects.create(work_session=self.stary, typ=self.typ, zacatek=self._cas(self.vcera, 11, 0))
        url = reverse("timetracking:opravit_pohyb", args=[pohyb.pk])
        self.assertEqual(self._klient(self.vedouci).get(url).status_code, 200)
        self.assertEqual(self._klient(self.kolega).get(url).status_code, 403)
        self.assertEqual(self._klient(self.cizi_vedouci).get(url).status_code, 403)

    # --- uložení opravy ---

    def _data_bloku(self, konec, next_url):
        return {
            "zacatek": f"{self.vcera:%Y-%m-%d}T10:00",
            "konec": f"{self.vcera:%Y-%m-%d}T{konec}",
            "poznamka": self.stary.poznamka,
            "next": next_url,
        }

    def test_vedouci_ulozi_opravu_a_vrati_se_na_next(self):
        odpoved = self._klient(self.vedouci).post(
            self._url_opravy(), self._data_bloku("15:45", reverse("reports:prehled_tymu")),
        )
        self.assertRedirects(odpoved, reverse("reports:prehled_tymu"), fetch_redirect_response=False)
        self.stary.refresh_from_db()
        self.assertEqual(self.stary.konec, self._cas(self.vcera, 15, 45))
        self.assertTrue(self.stary.opraveno)
        self.assertEqual(self.stary.poznamka, "moje poznámka")

    def test_next_mimo_web_se_ignoruje(self):
        odpoved = self._klient(self.employee).post(
            self._url_opravy(), self._data_bloku("15:45", "https://evil.example/"),
        )
        self.assertRedirects(odpoved, reverse("timetracking:dashboard"), fetch_redirect_response=False)

    def test_nejdriv_pohyb_pak_blok(self):
        pohyb = Pohyb.objects.create(
            work_session=self.stary, typ=self.typ, zacatek=self._cas(self.vcera, 11, 0),
            poznamka=ZNACKA_POHYB,
        )
        klient = self._klient(self.employee)
        klient.post(self._url_opravy(), self._data_bloku("15:45", ""))
        self.stary.refresh_from_db()
        self.assertIsNone(self.stary.konec)  # blok s otevřeným pohybem uzavřít nejde

        klient.post(reverse("timetracking:opravit_pohyb", args=[pohyb.pk]), {
            "zacatek": f"{self.vcera:%Y-%m-%d}T11:00", "konec": f"{self.vcera:%Y-%m-%d}T12:00",
            "poznamka": pohyb.poznamka,
        })
        pohyb.refresh_from_db()
        self.assertEqual(pohyb.konec, self._cas(self.vcera, 12, 0))
        self.assertEqual(pohyb.poznamka, "")

        klient.post(self._url_opravy(), self._data_bloku("15:45", ""))
        self.stary.refresh_from_db()
        self.assertEqual(self.stary.konec, self._cas(self.vcera, 15, 45))


class UkonceniPohybuNaKonciBlokuTests(TestCase):
    """Issue #68 — u pevné pracovní doby noční close_open_sessions sám ukončí
    zapomenutý pohyb typu s ukoncit_na_konec_bloku (i s jeho pracovním blokem)
    na konci bloku dne, kdy pohyb začal; jinak záznam jen označí jako dosud."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PEVNA
        self.employee.typ_uvazku.save()
        CasovyBlokUvazku.objects.create(
            typ_uvazku=self.employee.typ_uvazku, blok_od="07:30", blok_do="16:15",
            pondeli=True, utery=True, streda=True, ctvrtek=True,
        )
        CasovyBlokUvazku.objects.create(
            typ_uvazku=self.employee.typ_uvazku, blok_od="07:30", blok_do="15:00", patek=True,
        )
        self.lekar = TypPohybu.objects.create(
            nazev="Lékař", zkratka="Lekar",
            zapocitani_pruzna=TypPohybu.Zapocitani.ANO, ukoncit_na_konec_bloku=True,
        )
        self.obed = TypPohybu.objects.create(nazev="Oběd", zkratka="Obed")
        dnes = timezone.localdate()
        pondeli = dnes - timedelta(days=dnes.weekday() + 7)  # minulý týden
        self.streda = pondeli + timedelta(days=2)
        self.ctvrtek = pondeli + timedelta(days=3)
        self.patek = pondeli + timedelta(days=4)
        self.sobota = pondeli + timedelta(days=5)

    @staticmethod
    def _cas(datum, hodina, minuta=0):
        return timezone.make_aware(datetime.combine(datum, time(hodina, minuta)))

    def _otevreny(self, datum_bloku, datum_pohybu=None, hodina_pohybu=9, typ=None):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self._cas(datum_bloku, 7, 45),
        )
        pohyb = Pohyb.objects.create(
            work_session=session, typ=typ or self.lekar,
            zacatek=self._cas(datum_pohybu or datum_bloku, hodina_pohybu, 10),
        )
        return session, pohyb

    @staticmethod
    def _spust():
        out = StringIO()
        call_command("close_open_sessions", stdout=out)
        return out.getvalue()

    def _obnov(self, *zaznamy):
        for z in zaznamy:
            z.refresh_from_db()

    def test_ctvrtek_ukonci_pohyb_i_blok_v_16_15(self):
        session, pohyb = self._otevreny(self.ctvrtek)
        vystup = self._spust()
        self._obnov(session, pohyb)
        self.assertEqual(pohyb.konec, self._cas(self.ctvrtek, 16, 15))
        self.assertEqual(session.konec, self._cas(self.ctvrtek, 16, 15))
        self.assertTrue(pohyb.poznamka.startswith("[AUTOMATICKY] Ukončeno automaticky"))
        self.assertIn("(16:15)", session.poznamka)
        self.assertFalse(session.opraveno)
        self.assertIn("ukončeny automaticky v 16:15", vystup)

    def test_patek_ukonci_v_15_00(self):
        session, pohyb = self._otevreny(self.patek)
        self._spust()
        self._obnov(session, pohyb)
        self.assertEqual(pohyb.konec, self._cas(self.patek, 15, 0))
        self.assertEqual(session.konec, self._cas(self.patek, 15, 0))

    def test_jiny_typ_pevne_doby_se_ridi_svymi_bloky(self):
        jiny_typ = TypUvazku.objects.create(
            nazev="Pevná ranní", hodiny_denne=8, hodiny_tyydne=40,
            druh_pracovni_doby=TypUvazku.DruhPracovniDoby.PEVNA,
        )
        CasovyBlokUvazku.objects.create(
            typ_uvazku=jiny_typ, blok_od="06:00", blok_do="14:30", ctvrtek=True,
        )
        self.employee.typ_uvazku = jiny_typ
        self.employee.save()
        session, pohyb = self._otevreny(self.ctvrtek)
        self._spust()
        self._obnov(session, pohyb)
        self.assertEqual(pohyb.konec, self._cas(self.ctvrtek, 14, 30))
        self.assertEqual(session.konec, self._cas(self.ctvrtek, 14, 30))

    def test_otevreny_blok_bez_pohybu_jen_oznaci(self):
        session = WorkSession.objects.create(
            employee=self.employee, zacatek=self._cas(self.ctvrtek, 7, 45),
        )
        self._spust()
        session.refresh_from_db()
        self.assertIsNone(session.konec)
        self.assertTrue(session.poznamka.startswith(ZNACKA_SESSION.rstrip("\n")))

    def test_prepocita_denni_souhrn(self):
        self._otevreny(self.ctvrtek)
        self._spust()
        souhrn = WorkdaySummary.objects.get(employee=self.employee, datum=self.ctvrtek)
        self.assertEqual(souhrn.hrube_minuty, 510)  # 07:45–16:15, pohyb se u PEVNA neodečítá

    def test_druhy_beh_nic_nezmeni(self):
        session, pohyb = self._otevreny(self.ctvrtek)
        self._spust()
        self._obnov(session, pohyb)
        poznamka = session.poznamka
        vystup = self._spust()
        session.refresh_from_db()
        self.assertEqual(session.poznamka, poznamka)
        self.assertNotIn("ukončeny automaticky", vystup)

    def test_drive_oznaceny_zaznam_ukonci_a_odstrani_starou_znacku(self):
        session, pohyb = self._otevreny(self.ctvrtek)
        session.poznamka = ZNACKA_SESSION + "vlastní poznámka"
        session.save()
        pohyb.poznamka = ZNACKA_POHYB
        pohyb.save()
        self._spust()
        self._obnov(session, pohyb)
        self.assertIsNotNone(session.konec)
        self.assertNotIn("Odchod nebyl zaznamenán", session.poznamka)
        self.assertNotIn("Návrat z pohybu nebyl zaznamenán", pohyb.poznamka)
        self.assertTrue(session.poznamka.endswith("vlastní poznámka"))

    def _over_jen_oznaceno(self, session, pohyb):
        self._spust()
        self._obnov(session, pohyb)
        self.assertIsNone(pohyb.konec)
        self.assertIsNone(session.konec)
        self.assertTrue(pohyb.poznamka.startswith(ZNACKA_POHYB.rstrip("\n")))

    def test_typ_bez_priznaku_jen_oznaci(self):
        self._over_jen_oznaceno(*self._otevreny(self.ctvrtek, typ=self.obed))

    def test_pruzna_doba_jen_oznaci(self):
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PRUZNA
        self.employee.typ_uvazku.save()
        self._over_jen_oznaceno(*self._otevreny(self.ctvrtek))

    def test_den_bez_bloku_jen_oznaci(self):
        self._over_jen_oznaceno(*self._otevreny(self.sobota))

    def test_pohyb_po_konci_bloku_jen_oznaci(self):
        self._over_jen_oznaceno(*self._otevreny(self.ctvrtek, hodina_pohybu=17))

    def test_blok_z_jineho_dne_jen_oznaci(self):
        self._over_jen_oznaceno(*self._otevreny(self.streda, datum_pohybu=self.ctvrtek))

    def test_dnesni_pohyb_neukonci(self):
        ted = timezone.now()
        session = WorkSession.objects.create(employee=self.employee, zacatek=ted - timedelta(minutes=2))
        pohyb = Pohyb.objects.create(work_session=session, typ=self.lekar, zacatek=ted - timedelta(minutes=1))
        self._spust()
        self._obnov(session, pohyb)
        self.assertIsNone(pohyb.konec)
        self.assertIsNone(session.konec)


class SouvisleBlokyPruznaDobaTests(TestCase):
    """Bloky s mezerou nejvýše jedné minuty (konec 11:17, začátek 11:18) se
    u pružné pracovní doby počítají jako jeden souvislý blok."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.employee.typ_uvazku.druh_pracovni_doby = TypUvazku.DruhPracovniDoby.PRUZNA
        self.employee.typ_uvazku.save()
        self.den = timezone.localdate()

    def _blok(self, od, do, sekundy_od=0):
        return WorkSession.objects.create(
            employee=self.employee,
            zacatek=timezone.make_aware(datetime.combine(self.den, time(*od, sekundy_od))),
            konec=timezone.make_aware(datetime.combine(self.den, time(*do))),
        )

    def test_mezera_jedne_minuty_se_neztrati(self):
        self._blok((8, 0), (11, 17))
        self._blok((11, 18), (16, 0))
        souhrn = WorkdaySummary.prepocitej(self.employee, self.den)
        self.assertEqual(souhrn.hrube_minuty, 480)  # 8:00–16:00 bez ztráty minuty

    def test_mezera_s_vterinami_v_okamziku_prichodu_je_stale_souvisla(self):
        """Příchod kliknutím v 11:18:40 po odchodu zadaném na 11:17 — na displeji
        sousední minuty."""
        self._blok((8, 0), (11, 17))
        self._blok((11, 18), (16, 0), sekundy_od=40)
        souhrn = WorkdaySummary.prepocitej(self.employee, self.den)
        self.assertEqual(souhrn.hrube_minuty, 480)

    def test_mezera_dvou_minut_se_nepocita(self):
        self._blok((8, 0), (11, 17))
        self._blok((11, 19), (16, 0))
        souhrn = WorkdaySummary.prepocitej(self.employee, self.den)
        self.assertEqual(souhrn.hrube_minuty, 197 + 281)


DNES_TEST = date(2026, 10, 7)


class ZvoleneObdobiTests(TestCase):
    """Issue #87 — výběr měsíce a roku: výchozí, rozsah, neplatné hodnoty, odkazy."""

    def setUp(self):
        from django.test import RequestFactory
        from unittest import mock

        self.rf = RequestFactory()
        zamestnanec = vytvor_zamestnance()
        WorkdaySummary.objects.create(
            employee=zamestnanec, datum=date(2025, 11, 12),
            hrube_minuty=480, odpracovane_minuty=480, prescos_minuty=0,
        )
        patcher = mock.patch("timetracking.obdobi.timezone.localdate", return_value=DNES_TEST)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _obdobi(self, **get):
        from timetracking.obdobi import zvolene_obdobi
        return zvolene_obdobi(self.rf.get("/", get))

    def test_vychozi_je_aktualni_mesic(self):
        o = self._obdobi()
        self.assertEqual((o.rok, o.mesic), (2026, 10))
        self.assertTrue(o.je_aktualni)
        self.assertEqual(o.nazev, "Říjen 2026")

    def test_platny_minuly_mesic(self):
        o = self._obdobi(rok="2026", mesic="3")
        self.assertEqual((o.rok, o.mesic), (2026, 3))
        self.assertFalse(o.je_aktualni)

    def test_neplatne_hodnoty_davaji_aktualni_mesic(self):
        for get in (
            {"rok": "abc", "mesic": "9"}, {"rok": "2026", "mesic": "x"},
            {"rok": "2026", "mesic": "0"}, {"rok": "2026", "mesic": "13"},
            {"rok": "2026", "mesic": "11"},   # budoucnost
            {"rok": "2099", "mesic": "1"},    # budoucnost
            {"rok": "2025", "mesic": "10"},   # před prvními daty (11/2025)
            {"rok": "2020", "mesic": "1"},
        ):
            with self.subTest(get=get):
                o = self._obdobi(**get)
                self.assertEqual((o.rok, o.mesic), (2026, 10))

    def test_chybejici_cast_se_doplni_aktualni_hodnotou(self):
        o = self._obdobi(mesic="3")
        self.assertEqual((o.rok, o.mesic), (2026, 3))

    def test_sipky_a_hranice_rozsahu(self):
        prvni = self._obdobi(rok="2025", mesic="11")
        self.assertIsNone(prvni.predchozi)
        self.assertEqual(prvni.dalsi, (2025, 12))
        aktualni = self._obdobi()
        self.assertEqual(aktualni.predchozi, (2026, 9))
        self.assertIsNone(aktualni.dalsi)
        self.assertIsNone(aktualni.url_dalsi)

    def test_sipky_prechazeji_pres_hranici_roku(self):
        self.assertEqual(self._obdobi(rok="2026", mesic="1").predchozi, (2025, 12))
        self.assertEqual(self._obdobi(rok="2025", mesic="12").dalsi, (2026, 1))
        self.assertEqual(self._obdobi(rok="2026", mesic="1").url_predchozi, "?rok=2025&mesic=12")

    def test_roky_a_mesice_v_nabidce(self):
        o = self._obdobi()
        self.assertEqual(o.roky, [2025, 2026])
        self.assertEqual([m for m, _ in o.mesice], list(range(1, 11)))  # 2026: jen do října
        self.assertEqual([m for m, _ in self._obdobi(rok="2025", mesic="12").mesice], [11, 12])

    def test_bez_dat_je_povoleny_jen_aktualni_mesic(self):
        WorkdaySummary.objects.all().delete()
        o = self._obdobi(rok="2026", mesic="9")
        self.assertEqual((o.rok, o.mesic), (2026, 10))
        self.assertEqual(o.roky, [2026])
        self.assertIsNone(o.predchozi)

    def test_ostatni_parametry_se_zachovavaji_v_odkazech(self):
        o = self._obdobi(rok="2026", mesic="5", sekce="2", odbor="3")
        self.assertEqual(o.url_predchozi, "?sekce=2&odbor=3&rok=2026&mesic=4")
        self.assertEqual(o.url_dnes, "?sekce=2&odbor=3")


class VyberMesiceVykazTests(TestCase):
    """Issue #87 — Výkaz ukáže zvolený měsíc a ovladač, neplatné parametry nespadnou."""

    def setUp(self):
        from unittest import mock

        self.employee = vytvor_zamestnance()
        self.client = Client()
        self.client.force_login(self.employee.user)
        WorkdaySummary.objects.create(
            employee=self.employee, datum=date(2026, 9, 7),
            hrube_minuty=525, odpracovane_minuty=525, prescos_minuty=45,
        )
        WorkdaySummary.objects.create(
            employee=self.employee, datum=date(2026, 10, 5),
            hrube_minuty=480, odpracovane_minuty=480, prescos_minuty=0,
        )
        patcher = mock.patch("timetracking.obdobi.timezone.localdate", return_value=DNES_TEST)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_vychozi_ukaze_aktualni_mesic_a_ovladac(self):
        odpoved = self.client.get(reverse("timetracking:prehled_mesice"))
        self.assertEqual(odpoved.status_code, 200)
        self.assertContains(odpoved, "Výkaz – Říjen 2026")
        self.assertContains(odpoved, 'name="mesic"')
        self.assertContains(odpoved, "?rok=2026&amp;mesic=9")  # šipka na předchozí měsíc
        self.assertNotContains(odpoved, "Dnešní měsíc")
        self.assertEqual([s.datum for s in odpoved.context["souhrny"]], [date(2026, 10, 5)])

    def test_zvoleny_minuly_mesic(self):
        odpoved = self.client.get(reverse("timetracking:prehled_mesice"), {"rok": 2026, "mesic": 9})
        self.assertContains(odpoved, "Výkaz – Září 2026")
        self.assertContains(odpoved, "Dnešní měsíc")
        self.assertEqual([s.datum for s in odpoved.context["souhrny"]], [date(2026, 9, 7)])
        # odkaz na export nese zvolený měsíc
        self.assertContains(odpoved, "rok=2026&mesic=9")

    def test_neplatne_parametry_ukazuji_aktualni_mesic_bez_chyby(self):
        for get in ({"rok": "abc", "mesic": "13"}, {"rok": 2099, "mesic": 1}, {"rok": 2020, "mesic": 1}):
            with self.subTest(get=get):
                odpoved = self.client.get(reverse("timetracking:prehled_mesice"), get)
                self.assertEqual(odpoved.status_code, 200)
                self.assertContains(odpoved, "Výkaz – Říjen 2026")

    def test_stranka_nese_rozsah_pro_prepocet_mesicu_pri_zmene_roku(self):
        odpoved = self.client.get(reverse("timetracking:prehled_mesice"))
        self.assertContains(odpoved, 'id="rozsah-mesicu"')
        self.assertEqual(
            odpoved.context["obdobi"].rozsah_pro_skript["prvni"], [2026, 9],
        )


def vytvor_nepritomnosti_rijna_2026(employee):
    """Společná data testů #117 (Výkaz, Odbor, XLSX): dovolená Po–Út 12.–13. 10., home office
    St 14. 10., nemoc Čt 15. 10. (celé dny, bez WorkdaySummary), hodinová dovolená Pá 16. 10.
    9:00–11:30 a čekající dovolená Po 19. 10. Navíc nepoužitý aktivní typ OČR.
    Vrací `{"dovolena", "nemoc", "home_office", "ocr"}` (TypStavu)."""
    from leaves.models import TypStavu, ZadostOStav

    dovolena = TypStavu.objects.create(
        nazev="Dovolená", zkratka="DOV", odecita_ze_zustatku=True,
        kategorie_pro_prehled=TypStavu.KategoriePrehled.DOVOLENA,
        umoznuje_zadani_po_hodinach=True, barva="#2E8B57",
    )
    nemoc = TypStavu.objects.create(
        nazev="Nemoc", zkratka="NEM", vyzaduje_schvaleni=False, odecita_ze_zustatku=False,
    )
    home_office = TypStavu.objects.create(
        nazev="Home office test", zkratka="HOT", vyzaduje_schvaleni=False,
        odecita_ze_zustatku=False, je_pritomnost=True,
    )
    ocr = TypStavu.objects.create(
        nazev="Ošetřování člena rodiny", zkratka="OČR", vyzaduje_schvaleni=False,
        odecita_ze_zustatku=False,
    )

    def zadost(typ, od, do, **kwargs):
        kwargs.setdefault("stav", ZadostOStav.Stav.SCHVALENO)
        return ZadostOStav.objects.create(
            employee=employee, typ=typ, datum_od=od, datum_do=do, **kwargs,
        )

    zadost(dovolena, date(2026, 10, 12), date(2026, 10, 13))
    zadost(home_office, date(2026, 10, 14), date(2026, 10, 14))
    zadost(nemoc, date(2026, 10, 15), date(2026, 10, 15))
    zadost(dovolena, date(2026, 10, 16), date(2026, 10, 16), cas_od=time(9, 0), cas_do=time(11, 30))
    zadost(dovolena, date(2026, 10, 19), date(2026, 10, 19), stav=ZadostOStav.Stav.CEKA)
    # Dovolená v jiném měsíci se do října nepočítá.
    zadost(dovolena, date(2026, 11, 2), date(2026, 11, 2))
    # Zamítnutá a stornovaná se nikdy nezobrazují.
    zadost(dovolena, date(2026, 10, 20), date(2026, 10, 20), stav=ZadostOStav.Stav.ZAMITNUTO)
    zadost(dovolena, date(2026, 10, 21), date(2026, 10, 21), stav=ZadostOStav.Stav.STORNOVÁNO)
    # Den s hodinovou dovolenou má i docházku (vytvořeno až po žádosti, aby signál
    # nepřepsal ručně zadaný souhrn): 5 h práce + 2 h 30 min dovolené − 8 h normy.
    WorkdaySummary.objects.create(
        employee=employee, datum=date(2026, 10, 16),
        hrube_minuty=300, odpracovane_minuty=300, prescos_minuty=-30,
    )
    return {"dovolena": dovolena, "nemoc": nemoc, "home_office": home_office, "ocr": ocr}


class NepritomnostiVeVykazuTests(TestCase):
    """Issue #117 — měsíční Výkaz vypisuje všechny druhy nepřítomnosti."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typy = vytvor_nepritomnosti_rijna_2026(self.employee)
        self.client = Client()
        self.client.force_login(self.employee.user)
        self.url = reverse("timetracking:prehled_mesice")

    def _radky(self, response):
        return {r.datum: r for t in response.context["tydny"] for r in t.souhrny}

    def test_dny_bez_dochazky_maji_vlastni_radek_s_typem(self):
        response = self.client.get(self.url, {"rok": 2026, "mesic": 10})
        self.assertEqual(response.status_code, 200)
        radky = self._radky(response)

        self.assertEqual(sorted(radky), [date(2026, 10, d) for d in (12, 13, 14, 15, 16)])
        for den, zkratka in ((12, "DOV"), (13, "DOV"), (14, "HOT"), (15, "NEM")):
            radek = radky[date(2026, 10, den)]
            self.assertEqual(radek.odpracovane_minuty, 0)
            self.assertEqual([n.typ.zkratka for n in radek.nepritomnosti], [zkratka])
        # Čekající (19.), zamítnutá (20.) a stornovaná (21.) žádost řádek nevytvoří.
        for den in (19, 20, 21):
            self.assertNotIn(date(2026, 10, den), radky)

    def test_hodinova_dovolena_u_dne_s_dochazkou(self):
        radky = self._radky(self.client.get(self.url, {"rok": 2026, "mesic": 10}))
        (n,) = radky[date(2026, 10, 16)].nepritomnosti
        self.assertEqual((n.typ.zkratka, n.minuty, n.po_hodinach, n.casy), ("DOV", 150, True, "9:00–11:30"))
        self.assertEqual(radky[date(2026, 10, 16)].odpracovane_minuty, 300)

    def test_radky_bez_dochazky_nemeni_bilanci(self):
        response = self.client.get(self.url, {"rok": 2026, "mesic": 10})
        celkem = response.context["celkem"]
        # Jediný souhrn je 16. 10. (−30 min); přidané řádky přispívají nulami.
        self.assertEqual((celkem.prescas, celkem.nedostatek, celkem.bilance), (0, 30, -30))
        self.assertEqual(response.context["celkem_odpr"], 300)
        (tyden,) = response.context["tydny"]
        self.assertEqual((tyden.cislo, tyden.od, tyden.do), (42, date(2026, 10, 12), date(2026, 10, 18)))
        self.assertEqual((tyden.bilance.prescas, tyden.bilance.nedostatek), (0, 30))

    def test_souhrn_vsechny_aktivni_typy_a_pritomnost_zvlast(self):
        response = self.client.get(self.url, {"rok": 2026, "mesic": 10})
        souhrn = {r.typ.zkratka: (r.dny, r.minuty) for r in response.context["souhrn_nepritomnosti"]}
        # 2 celé dny × 8 h + 2 h 30 min hodinově; hodinová žádost se do dnů nepočítá.
        self.assertEqual(souhrn["DOV"], (2, 1110))
        self.assertEqual(souhrn["NEM"], (1, 480))
        # Všechny ostatní aktivní typy (i ty založené migracemi, např. IV) jsou v souhrnu s nulou.
        self.assertEqual(souhrn["OČR"], (0, 0))
        self.assertGreaterEqual(len(souhrn), 4)
        self.assertEqual({v for k, v in souhrn.items() if k not in ("DOV", "NEM")}, {(0, 0)})
        self.assertEqual(
            [(r.typ.zkratka, r.dny, r.minuty) for r in response.context["souhrn_pritomnosti"] if r.minuty],
            [("HOT", 1, 480)],
        )

        obsah = response.content.decode("utf-8")
        self.assertIn("Nepřítomnosti za měsíc", obsah)
        self.assertIn("18h 30min", obsah)
        self.assertIn("Přítomnost mimo pracoviště", obsah)
        self.assertIn("DOV 2h 30min", obsah)
        # Celodenní nepřítomnost ukazuje v řádku výkazu také započítaný čas (denní normu).
        self.assertIn("DOV 8h 0min", obsah)
        self.assertIn("NEM 8h 0min", obsah)

    def test_mesic_bez_nepritomnosti_ma_souhrn_s_pomlckami(self):
        from leaves.models import ZadostOStav

        ZadostOStav.objects.all().delete()
        response = self.client.get(self.url, {"rok": 2026, "mesic": 10})
        self.assertEqual(response.status_code, 200)
        (tyden,) = response.context["tydny"]
        self.assertEqual([s.datum for s in tyden.souhrny], [date(2026, 10, 16)])
        self.assertTrue(all(r.minuty == 0 for r in response.context["souhrn_nepritomnosti"]))
        self.assertTrue(all(r.minuty == 0 for r in response.context["souhrn_pritomnosti"]))
        self.assertContains(response, "Nepřítomnosti za měsíc")
        self.assertContains(response, "<td>—</td>", html=True)


class NepritomnostiHelperTests(TestCase):
    """Issue #117 — jediné místo, které skládá nepřítomnosti za měsíc."""

    def setUp(self):
        self.employee = vytvor_zamestnance()
        self.typy = vytvor_nepritomnosti_rijna_2026(self.employee)

    def test_jen_schvalene_zadosti_zvoleneho_mesice(self):
        from timetracking.nepritomnosti import nepritomnosti_za_mesic

        dny = nepritomnosti_za_mesic([self.employee], 2026, 10)[self.employee.pk]
        self.assertEqual(sorted(dny), [date(2026, 10, d) for d in (12, 13, 14, 15, 16)])
        self.assertEqual(
            set(nepritomnosti_za_mesic([self.employee], 2026, 11)[self.employee.pk]),
            {date(2026, 11, 2)},
        )
        self.assertEqual(nepritomnosti_za_mesic([self.employee], 2026, 9), {})
        self.assertEqual(nepritomnosti_za_mesic([], 2026, 10), {})

    def test_vikend_a_svatek_se_nevypisuji(self):
        from accounts.holidays_model import StatniSvatek, Zeme
        from leaves.models import ZadostOStav
        from timetracking.nepritomnosti import nepritomnosti_za_mesic

        zeme = Zeme.objects.create(kod="CZ", nazev="Česko")
        StatniSvatek.objects.create(zeme=zeme, datum=date(2026, 10, 28), nazev="Vznik ČSR")
        # Po 26. 10. – Ne 1. 11. přes státní svátek St 28. 10. a víkend.
        ZadostOStav.objects.create(
            employee=self.employee, typ=self.typy["nemoc"],
            datum_od=date(2026, 10, 26), datum_do=date(2026, 11, 1),
        )
        dny = nepritomnosti_za_mesic([self.employee], 2026, 10)[self.employee.pk]
        self.assertEqual(
            [d for d in sorted(dny) if d >= date(2026, 10, 26)],
            [date(2026, 10, d) for d in (26, 27, 29, 30)],
        )

    def test_pocet_dotazu_nezavisi_na_poctu_zamestnancu(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from leaves.models import ZadostOStav
        from timetracking.nepritomnosti import nepritomnosti_za_mesic

        druhy = vytvor_zamestnance("druhy@example.com", "0002")
        for den in (5, 6, 7):
            ZadostOStav.objects.create(
                employee=druhy, typ=self.typy["nemoc"],
                datum_od=date(2026, 10, den), datum_do=date(2026, 10, den),
            )
        with CaptureQueriesContext(connection) as jeden:
            nepritomnosti_za_mesic([self.employee], 2026, 10)
        with CaptureQueriesContext(connection) as oba:
            nepritomnosti_za_mesic([self.employee, druhy], 2026, 10)
        # PRUZNA úvazek nemá dotazy na bloky — počet dotazů nezávisí na počtu žádostí.
        self.assertEqual(len(jeden), len(oba))
