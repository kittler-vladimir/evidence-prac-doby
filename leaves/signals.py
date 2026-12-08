from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from django.utils import timezone

from accounts.models import Employee

from .models import TypStavu, ZadostOStav, ZadostOZruseni, ZustatekStavu, zadost_orezana


def _posli_email(subject: str, template: str, context: dict, recipients: list[str]):
    """Pomocná funkce pro odesílání e-mailu."""
    if not recipients:
        return
    body = render_to_string(template, context)
    send_mail(
        subject=subject,
        message=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=recipients,
        fail_silently=True,
    )


@receiver(post_save, sender=Employee)
def zaloz_zustatky_noveho_zamestnance(sender, instance, created, raw=False, **kwargs):
    """Nový aktivní zaměstnanec dostane hned zůstatky stavů pro letošní rok — stejné, jaké
    by mu k 1. lednu založil příkaz obnov_rocni_naroky (typy odečítající ze zůstatku).
    Už existující zůstatek se u nového zaměstnance nepřepisuje.

    Při (opětovné) aktivaci neaktivního zaměstnance (Employee.save() nastaví
    _byl_aktivovan) se letošnímu zůstatku každého takového typu nastaví nárok na
    výchozí hodnotu — chybějící zůstatek se založí. Už čerpané hodiny se nemění;
    běžné další uložení aktivního zaměstnance nedělá nic."""
    if raw or not instance.aktivni:
        return
    aktivace = getattr(instance, "_byl_aktivovan", False)
    if not (created or aktivace):
        return

    # Dovolená a indispoziční volno mají globální nárok vždy, i kdyby u nich admin
    # nezaškrtl odecita_ze_zustatku (stejný výběr jako „Moje žádosti“ v leaves.views).
    typy = TypStavu.objects.filter(aktivni=True).filter(
        Q(odecita_ze_zustatku=True)
        | Q(kategorie_pro_prehled__in=[
            TypStavu.KategoriePrehled.DOVOLENA,
            TypStavu.KategoriePrehled.INDISPOZICNI_VOLNO,
        ])
    )
    dnes = timezone.localdate()
    for typ in typy:
        vychozi_narok = typ.vychozi_narok(dnes)
        if aktivace:
            ZustatekStavu.objects.update_or_create(
                employee=instance, rok=dnes.year, typ=typ,
                defaults={"narok_hodin": vychozi_narok},
            )
        else:
            ZustatekStavu.objects.get_or_create(
                employee=instance, rok=dnes.year, typ=typ,
                defaults={"narok_hodin": vychozi_narok},
            )


@receiver(post_save, sender=ZadostOStav)
def prepocitej_souhrny_hodinove_zadosti(sender, instance, created, **kwargs):
    """Schválená hodinová žádost se počítá do denní normy ve Výkazu (#82) — po vzniku
    nebo přechodu stavu se přepočítají už existující denní souhrny jejích dnů. Dny bez
    souhrnu (bez uzavřeného bloku docházky) se nezakládají."""
    zadost = instance
    if not zadost.je_po_hodinach:
        return
    if not (created or getattr(zadost, "_stav_se_zmenil", True)):
        return

    from timetracking.models import WorkdaySummary

    for den in zadost.hodiny_po_dnech():
        if WorkdaySummary.objects.filter(employee=zadost.employee, datum=den).exists():
            WorkdaySummary.prepocitej(zadost.employee, den)


@receiver(post_save, sender=ZadostOStav)
def notifikace_zadost(sender, instance, created, **kwargs):
    """
    Odesílá e-mailové notifikace:
    - při vytvoření žádosti → schvalovateli
    - při schválení → zaměstnanci
    - při zamítnutí → zaměstnanci
    """
    zadost = instance
    if getattr(zadost, "_bez_notifikace", False):
        return  # část rozdělené žádosti (ZadostOStav.zrus), ne nová žádost

    if created:
        # Notifikace schvalovateli
        if zadost.schvalovatele and zadost.schvalovatele.email:
            _posli_email(
                subject=f"Nová žádost o {zadost.typ.nazev.lower()} – {zadost.employee.jmeno}",
                template="leaves/emails/nova_zadost.txt",
                context={"zadost": zadost},
                recipients=[zadost.schvalovatele.email],
            )
        return

    # Poslat jen při skutečném přechodu stavu, ne při každém dalším uložení
    # už vyřízené žádosti (viz ZadostOStav.save()).
    if not getattr(zadost, "_stav_se_zmenil", True):
        return

    # Při změně stavu
    if zadost.stav == ZadostOStav.Stav.SCHVALENO:
        if zadost.samoschvaleno:
            return  # schválil si to sám — e-mail sám sobě nedává smysl (#90)
        _posli_email(
            subject=f"Vaše žádost o {zadost.typ.nazev.lower()} byla schválena",
            template="leaves/emails/schvaleno.txt",
            context={"zadost": zadost},
            recipients=[zadost.employee.email],
        )

    elif zadost.stav == ZadostOStav.Stav.ZAMITNUTO:
        _posli_email(
            subject=f"Vaše žádost o {zadost.typ.nazev.lower()} byla zamítnuta",
            template="leaves/emails/zamitnuto.txt",
            context={"zadost": zadost},
            recipients=[zadost.employee.email],
        )


@receiver(post_save, sender=ZadostOZruseni)
def notifikace_zruseni(sender, instance, created, **kwargs):
    """E-maily k žádosti o zrušení schválené žádosti (#100): nová → schvalovateli,
    schválená/zamítnutá → zaměstnanci (zrušení schválené sám sobě e-mail nedává)."""
    zruseni = instance
    zadost = zruseni.zadost
    kontext = {"zruseni": zruseni, "zadost": zadost}

    if created:
        if zruseni.schvalovatel and zruseni.schvalovatel.email:
            _posli_email(
                subject=f"Žádost o zrušení – {zadost.employee.jmeno}",
                template="leaves/emails/zruseni_nove.txt",
                context=kontext,
                recipients=[zruseni.schvalovatel.email],
            )
        return

    if not getattr(zruseni, "_stav_se_zmenil", True):
        return

    if zruseni.stav == ZadostOZruseni.Stav.SCHVALENO:
        if zruseni.samoschvaleno:
            return
        _posli_email(
            subject=f"Zrušení vaší žádosti o {zadost.typ.nazev.lower()} bylo schváleno",
            template="leaves/emails/zruseni_schvaleno.txt",
            context=kontext,
            recipients=[zadost.employee.email],
        )
    elif zruseni.stav == ZadostOZruseni.Stav.ZAMITNUTO:
        _posli_email(
            subject=f"Zrušení vaší žádosti o {zadost.typ.nazev.lower()} bylo zamítnuto",
            template="leaves/emails/zruseni_zamitnuto.txt",
            context=kontext,
            recipients=[zadost.employee.email],
        )


@receiver(zadost_orezana)
def notifikace_orezani(sender, orezani, **kwargs):
    """Přednostní žádost (nemoc, OČR) zkrátila nebo zrušila jinou žádost (#120): e-mail
    dostane zaměstnanec a schvalovatel zkrácené žádosti (je-li to někdo jiný)."""
    zadost = orezani.zadost
    prijemci = [(zadost.employee.email, False)]
    schvalovatel = zadost.schvalovatele
    if schvalovatel and schvalovatel.pk != zadost.employee_id:
        prijemci.append((schvalovatel.email, True))
    for email, pro_schvalovatele in prijemci:
        _posli_email(
            subject=(
                f"Žádost o {zadost.typ.nazev.lower()} byla "
                f"{'zrušena' if orezani.cela else 'zkrácena'} – {zadost.employee.jmeno}"
            ),
            template="leaves/emails/orezano.txt",
            context={"orezani": orezani, "zadost": zadost, "pro_schvalovatele": pro_schvalovatele},
            recipients=[email] if email else [],
        )
