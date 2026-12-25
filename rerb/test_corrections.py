"""Corrections du 25/12/2026 : gares annulées, sens de marche, état partagé d'une autre version, réglages du lissage.

Aucun réseau. Cas observé le 25/12 : trains KAFE limités à Antony, Les Baconnets annulée mais avec son heure théorique.
"""
import json
import unittest
from datetime import timedelta

from lissage import Lisseur
from magasin import compresser_json
from memoire import Memoire
from position import Etat, Passage, Train, estimer
from serveur import CSV_GARES, TRACE, _charger, calculer_trains, construire_contexte
from test_relayeur import Monde
from test_serveur import T0, appel, course, releve_de


def h(minutes):
    return T0 + timedelta(minutes=minutes)


def p(gare, arrivee, annule=False):
    return Passage(gare, h(arrivee), h(arrivee) + timedelta(seconds=30), annule)


def trois_km(_a, _b):
    return 3000.0


class TestGareAnnulee(unittest.TestCase):
    def test_gare_annulee_au_milieu_le_train_passe_sans_arret(self):
        e = estimer(Train([p("A", 0), p("B", 4, True), p("C", 8)], T0), h(4), trois_km)
        self.assertEqual((e.etat, e.gare, e.gare_suivante), (Etat.EN_ROUTE, "A", "C"))

    def test_train_raccourci_finit_a_la_derniere_gare_desservie(self):
        t = Train([p("A", 0), p("B", 4), p("C", 8, True)], T0)
        self.assertEqual(estimer(t, h(2), trois_km).etat, Etat.EN_ROUTE)
        self.assertEqual(estimer(t, h(6), trois_km).etat, Etat.TERMINE)

    def test_origine_annulee_le_train_part_plus_loin(self):
        t = Train([p("A", 0, True), p("B", 4), p("C", 8)], T0)
        self.assertEqual(estimer(t, h(2), trois_km).etat, Etat.POSITION_INCONNUE)
        self.assertEqual(estimer(t, h(6), trois_km).gare, "B")

    def test_tout_annule_reste_non_place(self):
        e = estimer(Train([p("A", 0, True), p("B", 4, True)], T0), h(2), trois_km)
        self.assertEqual((e.etat, e.motif), (Etat.NON_PLACE, "train annulé"))

    def test_gare_annulee_sans_heure_ne_gene_pas(self):
        t = Train([p("A", 0), Passage("B", None, None, True), p("C", 8)], T0)
        self.assertEqual(estimer(t, h(4), trois_km).etat, Etat.EN_ROUTE)

    def test_memoire_heure_theorique_de_la_gare_annulee_avant_une_gare_deja_passee(self):
        # B, en retard, est passée à 6 min ; C, annulée, garde son heure théorique de 5 min ; terminus D
        m = Memoire()
        m.consolider("k", Train([p("A", 0), p("B", 6), p("C", 5, True), p("D", 10)], T0))
        out = m.consolider("k", Train([p("C", 5, True), p("D", 10)], h(7)))
        servies = {x.gare: x for x in out.passages if not x.annule}
        self.assertEqual(sorted(servies), ["A", "B", "D"])
        self.assertEqual(servies["B"].arrivee, h(6), "l'heure de B n'est pas ramenée à celle de la gare annulée")
        self.assertEqual(estimer(out, h(8), trois_km).gare, "B")

    def test_memoire_gare_connue_puis_annulee_n_est_pas_en_double(self):
        m = Memoire()
        m.consolider("k", Train([p("A", 0), p("B", 4), p("C", 8)], T0))
        out = m.consolider("k", Train([p("B", 4, True), p("C", 8)], h(1)))
        self.assertEqual([(x.gare, x.annule) for x in out.passages], [("A", False), ("B", True), ("C", False)])

    def test_memoire_il_ne_reste_que_des_gares_annulees(self):
        m = Memoire()
        m.consolider("k", Train([p("A", 0), p("B", 4), p("C", 8, True)], T0))
        out = m.consolider("k", Train([p("C", 8, True)], h(5)))
        self.assertEqual([x.gare for x in out.passages if not x.annule], ["A", "B"])

    def test_memoire_trajet_raccourci_puis_retabli(self):
        # 25/12 : limité à B (arrivée sans départ), C et D annulées ; PRIM rétablit la suite alors que B est passée
        m = Memoire()
        m.consolider("k", Train([p("A", 0), Passage("B", h(4), None), p("C", 8, True), p("D", 12, True)], T0))
        out = m.consolider("k", Train([p("C", 10), p("D", 14)], h(5)))
        self.assertEqual([x.gare for x in out.passages], ["A", "B", "C", "D"])
        e = estimer(out, h(7), trois_km)
        self.assertEqual((e.etat, e.gare, e.gare_suivante, e.repare), (Etat.EN_ROUTE, "B", "C", True))

    def test_depart_theorique_avant_l_arrivee_revisee(self):
        t = Train([Passage("A", h(9), h(1)), p("B", 14)], h(8))
        self.assertEqual(estimer(t, h(9.2), trois_km).etat, Etat.A_QUAI)
        self.assertEqual(estimer(t, h(12), trois_km).etat, Etat.EN_ROUTE)

    def test_depart_repare_jamais_apres_l_arrivee_suivante(self):
        t = Train([p("A", 0), Passage("B", h(4), None), p("C", 4.1)], T0)
        self.assertEqual(estimer(t, h(2), trois_km).etat, Etat.EN_ROUTE)

    def test_lissage_la_gare_annulee_ne_repousse_pas_les_autres(self):
        lisseur = Lisseur(tolerance_s=0, biais_s=10)
        t = Train([p("A", 0), p("B", 5, True), p("C", 5.2), p("D", 10)], T0)
        lisseur.avancer({"k": t}, T0)
        out = {x.gare: x for x in lisseur.appliquer("k", t, h(1)).passages}
        self.assertEqual(out["C"].arrivee, h(5.2) + timedelta(seconds=10))


class TestSensDeMarche(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.distance, cls.localiser, cls.nom = map(staticmethod, construire_contexte())
        cls.numero = {g.name: n for n, g in _charger(CSV_GARES, TRACE)[0].items()}

    def ref(self, nom):
        return f"STIF:StopArea:SP:{self.numero[nom]}:"

    def test_toutes_les_paires_voisines_ont_deux_sens_opposes(self):
        for a, b in _charger(CSV_GARES, TRACE)[1].neighbor_pairs():
            ra, rb = f"STIF:StopArea:SP:{a}:", f"STIF:StopArea:SP:{b}:"
            self.assertEqual({self.localiser.sens(ra, rb), self.localiser.sens(rb, ra)}, {"nord", "sud"}, (a, b))

    def test_sens_connus_y_compris_la_ou_la_latitude_trompe(self):
        for a, b in (("Robinson", "Bourg-la-Reine"), ("Palaiseau - Villebon", "Massy - Palaiseau"),
                     ("Aéroport CDG 1 (Terminal 3) - RER", "Aéroport Charles de Gaulle 2 (Terminal 2)"),
                     ("Aulnay-sous-Bois", "Mitry - Claye"), ("Luxembourg", "Gare du Nord")):
            self.assertEqual(self.localiser.sens(self.ref(a), self.ref(b)), "nord", (a, b))
            self.assertEqual(self.localiser.sens(self.ref(b), self.ref(a)), "sud", (b, a))

    def test_reference_inconnue(self):
        self.assertIsNone(self.localiser.sens("illisible", self.ref("Robinson")))

    def test_le_sens_reste_stable_dans_les_courbes(self):
        a, b = self.ref("Lozère"), self.ref("Palaiseau - Villebon")
        r = releve_de(course("T", [appel(a, 0, 25), appel(b, 300, 325)]))
        trains = [calculer_trains(r, T0 + timedelta(seconds=s), self.distance, self.localiser, self.nom)[0] for s in range(30, 300, 10)]
        self.assertEqual({t["sens"] for t in trains}, {"nord"})
        self.assertTrue(any(90 <= t["cap"] < 270 for t in trains), "le cap seul se tromperait ici")


class TestEtatDUneAutreVersion(unittest.TestCase):
    def test_format_inconnu_le_site_repart_au_lieu_de_se_bloquer(self):
        for cle in ("releve", "lisseur", "memoire"):
            for valeur in (compresser_json({"v": 99}), "pas du gzip"):
                with self.subTest(cle=cle, valeur=valeur[:12]):
                    m = Monde()
                    m.copie().lire(m.maintenant())
                    m.magasin.ecrire(cle, valeur)
                    m.t = 61
                    vue = m.copie().lire(m.maintenant())
                    self.assertIsNone(vue.erreur)
                    self.assertEqual(len(m.prim.appels), 2)

    def test_garde_fous_du_quota_illisibles_aucun_appel(self):
        for cle, valeur in (("derniere_tentative", "pas une date"), ("prim_bloque", {"jusqu": "pas une date"})):
            from serveur import CLE_BLOCAGE, CLE_DERNIERE_TENTATIVE
            cle = {"derniere_tentative": CLE_DERNIERE_TENTATIVE, "prim_bloque": CLE_BLOCAGE}[cle]
            with self.subTest(cle=cle):
                m = Monde()
                m.magasin.ecrire(cle, valeur)
                self.assertIn("illisible", m.copie().lire(m.maintenant()).erreur)
                self.assertEqual(m.prim.appels, [])

    def test_les_reglages_du_code_l_emportent_sur_ceux_de_l_etat(self):
        ancien = Lisseur(biais_s=99).exporter()
        nouveau = Lisseur()
        nouveau.importer(json.loads(json.dumps(ancien)))
        self.assertEqual(nouveau.exporter()["reglages"], Lisseur().exporter()["reglages"])


if __name__ == "__main__":
    unittest.main()
