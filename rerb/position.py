"""Estimer la position d'un train à l'instant t (niveau 1, vitesse constante).

Fonction pure : `t` est un paramètre, jamais l'heure du Mac.

Qui fait quoi :
• lire_train       : un EstimatedVehicleJourney PRIM -> Train (heure estimée sinon théorique).
• estimer          : (train, t, distance) -> Estimation (état, distance depuis la gare précédente, périmé).
• Reseau           : distance entre gares NON voisines = somme des couples voisins (chemin unique d'un arbre).
• distance_depuis_reseau : adapte un Reseau (numéros de gares) aux identifiants PRIM.

Décisions du 13/11/2026 : origine sans arrivée -> arrivée = départ ; terminus sans départ ->
départ = arrivée ; arrivée avant le départ de la gare d'avant ou train annulé -> « non placé » avec motif (une gare annulée est
ignorée, le train roule entre les autres : 25/12/2026, voir passages_desservis) ; données plus
vieilles que 15 min -> drapeau « périmé » (train placé quand même) ; gare précédente retirée ->
« position inconnue ».
"""
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from stops import StopNotFound, stop_area_number

SEUIL_PERIME = timedelta(minutes=15)
# Décision du 13/11 : terminus sans départ -> départ = arrivée. Amendée le 17/11 (retour d'usage : le train disparaissait à l'instant
# d'arriver) : le départ est posé 60 s après l'arrivée. Valeur par défaut, à ajuster.
SEJOUR_TERMINUS = timedelta(seconds=60)
# Décision du 18/11 (relevé à Palaiseau : arrêt réel 17 à 32 s, PRIM annonce 63 à 77 s) : à une gare intermédiaire le départ est
# recalculé = arrivée PRIM + séjour. L'arrivée PRIM reste la référence ; la vitesse de roulage s'ajuste d'elle-même (interpolation
# départ -> arrivée suivante).
SEJOUR_QUAI = timedelta(seconds=25)
SEJOUR_GARE_DENSE = timedelta(seconds=30)
# Numéros de gare (StopArea) à fort trafic : Châtelet - Les Halles, Gare du Nord, Saint-Michel Notre-Dame, Luxembourg, Massy - Palaiseau,
# Aéroport CDG 1, Aéroport Charles de Gaulle 2.
GARES_DENSES = frozenset({"45102", "462394", "44877", "43833", "58774", "462398", "473364"})
# Au-delà, PRIM annonce une vraie retenue (régulation, incident) : on ne raccourcit pas. 120 s décidé le 18/11 : les arrêts annoncés
# du relevé du matin (849 arrêts, toute la ligne) vont jusqu'à 97 s, aucun au-dessus de 180 s ; à revoir avec des données d'un jour perturbé.
ARRET_ANNONCE_MAX = timedelta(seconds=120)
# Train « retenu » (décision du 21/11) : PRIM repousse l'arrivée de plus de RETENUE_MIN (voir lissage.py) alors que le train roule ;
# il continue à sa vitesse jusqu'à ATTENTE_RETENUE_M avant la gare (ou là où il est déjà), y attend en pleine voie, puis repart pour arriver à l'heure PRIM.
ATTENTE_RETENUE_M = 150.0
FRACTION_ATTENTE_MAX = 0.98


class DistanceInconnue(ValueError):
    """Pas de distance connue entre deux gares."""


class Etat(Enum):
    A_QUAI = "à quai"
    EN_ROUTE = "en route"
    POSITION_INCONNUE = "position inconnue"
    TERMINE = "terminé"
    NON_PLACE = "non placé"


@dataclass(frozen=True)
class Passage:
    gare: str
    arrivee: "datetime | None"
    depart: "datetime | None"
    annule: bool = False
    reconstruit: bool = False  # heures prises dans la mémoire (gare retirée par PRIM), voir memoire.py
    repare: bool = False       # heure ramenée en arrière pour rester cohérente avec la gare suivante
    retenu_depuis: "datetime | None" = None   # arrivée adoptée AVANT la révision de plus de 120 s (le train arrivait alors à cette heure)
    retenu_le: "datetime | None" = None       # instant où PRIM a repoussé l'arrivée (le train est alors retenu en pleine voie)


@dataclass(frozen=True)
class Train:
    passages: list
    recorded_at: "datetime | None"


@dataclass(frozen=True)
class Estimation:
    etat: Etat
    motif: "str | None" = None
    gare: "str | None" = None          # gare à quai, ou gare précédente (en route)
    gare_suivante: "str | None" = None
    fraction: "float | None" = None
    distance_m: "float | None" = None  # depuis `gare`
    longueur_m: "float | None" = None  # en route : longueur du tronçon gare -> gare_suivante
    duree_s: "float | None" = None     # en route : durée annoncée du tronçon (départ -> arrivée suivante)
    perime: bool = False
    reconstruit: bool = False          # une des gares utilisées vient de la mémoire
    repare: bool = False               # une des gares utilisées a une heure réparée
    retenu: bool = False               # en route mais à l'arrêt en pleine voie : PRIM a repoussé l'arrivée de plus de 120 s


def passages_desservis(train):
    """Passages non annulés. Un train raccourci ou sans arrêt à une gare garde ses autres passages ; PRIM laisse à la gare annulée son
    heure théorique, qui peut tomber entre deux heures révisées : elle ne doit donc jamais entrer dans l'ordre des gares."""
    return [p for p in train.passages if not p.annule]


def sejour_gare(gare):
    """Séjour à quai retenu pour une gare : 30 s si elle est dans GARES_DENSES, sinon 25 s (identifiant illisible compris)."""
    try:
        return SEJOUR_GARE_DENSE if stop_area_number(gare) in GARES_DENSES else SEJOUR_QUAI
    except StopNotFound:
        return SEJOUR_QUAI


def depart_effectif(gare, arrivee, depart):
    """Départ retenu à une gare intermédiaire : arrivée + séjour si PRIM annonce un arrêt plus long (jusqu'à ARRET_ANNONCE_MAX), sinon inchangé."""
    sejour = sejour_gare(gare)
    return arrivee + sejour if sejour < depart - arrivee <= ARRET_ANNONCE_MAX else depart


def _heure(texte):
    return datetime.fromisoformat(texte.replace("Z", "+00:00")) if texte else None


def lire_train(ej):
    """EstimatedVehicleJourney (JSON PRIM décodé) -> Train. Estimée sinon théorique ; CANCELLED -> annulé."""
    calls = ej.get("EstimatedCalls") or []
    if isinstance(calls, dict):
        calls = calls.get("EstimatedCall") or []
    passages = []
    for c in calls:
        arrivee = _heure(c.get("ExpectedArrivalTime") or c.get("AimedArrivalTime"))
        depart = _heure(c.get("ExpectedDepartureTime") or c.get("AimedDepartureTime"))
        annule = "CANCELLED" in (c.get("ArrivalStatus"), c.get("DepartureStatus"))
        passages.append(Passage(c["StopPointRef"]["value"], arrivee, depart, annule))
    return Train(passages, _heure(ej.get("RecordedAtTime")))


def _non_place(motif, perime):
    return Estimation(Etat.NON_PLACE, motif=motif, perime=perime)


def _fraction_en_route(suivant, depart, arrivee_suiv, t, longueur):
    """(fraction du tronçon parcourue, retenu ?) à l'instant t. Cas normal : linéaire entre le départ et l'arrivée. Train retenu (suivant.retenu_depuis) :
    même vitesse qu'avant la révision jusqu'à la fraction d'attente (150 m avant la gare, ou la fraction déjà atteinte au moment de la révision),
    arrêt, puis reprise à la même vitesse pour arriver à l'heure adoptée."""
    ancienne, revision = suivant.retenu_depuis, suivant.retenu_le
    if ancienne is None or revision is None or not depart < ancienne < arrivee_suiv:
        return (t - depart) / (arrivee_suiv - depart), False
    duree = ancienne - depart
    f_att = max(0.5, 1 - ATTENTE_RETENUE_M / longueur) if longueur > 0 else 0.5
    f_deja = min(max((revision - depart) / duree, 0.0), 1.0)
    f_att = min(max(f_att, f_deja), FRACTION_ATTENTE_MAX)
    arret, reprise = depart + f_att * duree, arrivee_suiv - (1 - f_att) * duree
    if t < arret:
        return (t - depart) / duree, False
    if t < reprise:
        return f_att, True
    return f_att + (1 - f_att) * (t - reprise) / (arrivee_suiv - reprise), False


def estimer(train, t, distance, seuil_perime=SEUIL_PERIME):
    """Position estimée du train à l'instant t.

    distance(gare_a, gare_b) -> mètres le long des rails ; lève DistanceInconnue si inconnue.
    """
    perime = train.recorded_at is None or (t - train.recorded_at) > seuil_perime

    if not train.passages:
        return _non_place("aucun passage", perime)
    passages = passages_desservis(train)
    if len(passages) < len(train.passages) and len(passages) < 2:   # moins de deux gares desservies : plus de trajet
        return _non_place("train annulé", perime)

    # trier par heure (53 trains sur 56 arrivent en désordre), sans heure -> manquantes
    def cle(p):
        return p.arrivee or p.depart

    if any(cle(p) is None for p in passages):
        return _non_place("heures manquantes", perime)
    ordre = sorted(passages, key=cle)

    # origine sans arrivée -> arrivée = départ ; terminus sans départ -> départ = arrivée
    horaires = []
    dernier = len(ordre) - 1
    for i, p in enumerate(ordre):
        arrivee, depart = p.arrivee, p.depart
        repare = p.repare
        if arrivee is None and i == 0:
            arrivee = depart
        if depart is None and i == dernier:
            depart = arrivee + SEJOUR_TERMINUS   # PRIM ne donne pas de départ au terminus : le train reste à quai un moment avant de disparaître
        elif arrivee is not None and depart is not None and i < dernier:
            depart = depart_effectif(p.gare, arrivee, depart)   # arrêt annoncé trop long : ramené au séjour mesuré, jamais d'allongement
        # Ancien terminus d'un trajet prolongé : PRIM n'y met pas de départ, ou laisse le départ théorique, antérieur à l'arrivée révisée.
        # L'arrivée fait foi (25/12/2026) ; sans arrivée, le train est réputé arrivé à l'heure de son départ.
        if arrivee is None:
            arrivee, repare = depart, True
        elif depart is None or depart < arrivee:
            depart, repare = arrivee + (SEJOUR_TERMINUS if i == dernier else sejour_gare(p.gare)), True
            suivante = None if i == dernier else ordre[i + 1].arrivee
            if suivante is not None and arrivee <= suivante < depart:
                depart = suivante
        horaires.append((p.gare, arrivee, depart, p.reconstruit, repare))

    # cohérence : on arrive après être reparti de la gare d'avant
    for i, (_, arrivee, _d, _r, _p) in enumerate(horaires):
        if i > 0 and arrivee < horaires[i - 1][2]:
            return _non_place("heures incohérentes", perime)

    if t < horaires[0][1]:
        return Estimation(Etat.POSITION_INCONNUE, motif="avant la 1re gare de la liste", perime=perime)
    if t > horaires[-1][2]:
        return Estimation(Etat.TERMINE, perime=perime)

    for i, (gare, arrivee, depart, recon, repare) in enumerate(horaires):
        if arrivee <= t <= depart:
            return Estimation(Etat.A_QUAI, gare=gare, distance_m=0.0, perime=perime,
                              reconstruit=recon, repare=repare)
        if i + 1 < len(horaires) and depart < t < horaires[i + 1][1]:
            suivante, arrivee_suiv = horaires[i + 1][0], horaires[i + 1][1]
            recon = recon or horaires[i + 1][3]
            repare = repare or horaires[i + 1][4]
            try:
                longueur = distance(gare, suivante)
            except DistanceInconnue as erreur:
                return _non_place(f"distance inconnue ({erreur})", perime)
            f, retenu = _fraction_en_route(ordre[i + 1], depart, arrivee_suiv, t, longueur)
            return Estimation(Etat.EN_ROUTE, gare=gare, gare_suivante=suivante,
                              fraction=f, distance_m=f * longueur, perime=perime,
                              longueur_m=longueur, duree_s=(arrivee_suiv - depart).total_seconds(),
                              reconstruit=recon, repare=repare, retenu=retenu)
    raise AssertionError("inatteignable : t est entre la 1re arrivée et le dernier départ")


class Reseau:
    """Arbre des gares voisines : distance entre deux gares = somme le long du chemin unique."""

    def __init__(self, paires):
        """paires : {(gare_a, gare_b): mètres} pour les couples de gares voisines."""
        self._voisins = {}
        for (a, b), m in paires.items():
            self._voisins.setdefault(a, []).append((b, m))
            self._voisins.setdefault(b, []).append((a, m))

    def distance(self, a, b):
        for g in (a, b):
            if g not in self._voisins:
                raise DistanceInconnue(f"gare inconnue : {g}")
        if a == b:
            return 0.0
        vus = {a: 0.0}
        file = deque([a])
        while file:
            courant = file.popleft()
            for voisin, m in self._voisins[courant]:
                if voisin not in vus:
                    vus[voisin] = vus[courant] + m
                    if voisin == b:
                        return vus[voisin]
                    file.append(voisin)
        raise DistanceInconnue(f"gares non reliées : {a} et {b}")

    def chemin(self, a, b):
        """Gares traversées de a à b (chemin unique de l'arbre), extrémités comprises."""
        for g in (a, b):
            if g not in self._voisins:
                raise DistanceInconnue(f"gare inconnue : {g}")
        parents = {a: None}
        file = deque([a])
        while file:
            courant = file.popleft()
            if courant == b:
                break
            for voisin, _ in self._voisins[courant]:
                if voisin not in parents:
                    parents[voisin] = courant
                    file.append(voisin)
        if b not in parents:
            raise DistanceInconnue(f"gares non reliées : {a} et {b}")
        gares = []
        while b is not None:
            gares.append(b)
            b = parents[b]
        return gares[::-1]


def sens_depuis_reseau(reseau, centre, nord):
    """-> sens(gare_a, gare_b) : « nord », « sud » ou None (inconnu). Numéros de gares. Rang d'une gare = distance à `centre`, comptée
    négativement si le chemin vers `nord` (gare voisine au nord) passe par `centre`. Ne dépend pas des courbes de la voie."""
    def rang(gare):
        d = reseau.distance(gare, centre)
        return -d if centre in reseau.chemin(gare, nord) else d

    def sens(a, b):
        try:
            ecart = rang(b) - rang(a)
        except DistanceInconnue:
            return None
        return None if ecart == 0 else ("nord" if ecart > 0 else "sud")
    return sens


def distance_depuis_reseau(reseau):
    """Adapte un Reseau indexé par numéro de gare aux identifiants PRIM 'STIF:StopArea:SP:<n>:'."""
    def distance(ref_a, ref_b):
        try:
            return reseau.distance(stop_area_number(ref_a), stop_area_number(ref_b))
        except StopNotFound as erreur:
            raise DistanceInconnue(str(erreur)) from None
    return distance
