# Natixis (épargne salariale PEE) — collecte

> Source de vérité = le code : `cpt_fetch_NATIXIS.py` (collecte) et
> `cpt_format_NATIXIS.py` (parsing). Descriptif opérateur (GUI onglet Sites) =
> constante `DESCRIPTION` du fetch. Ci-dessous, seulement le « pourquoi » non déductible du code.

**En bref.** PEE, compte unique. Login sans 2FA classique (SMS/OTP) mais assistant
« appareil de confiance » à écarter. La collecte imprime **2 PDF** (positions + opérations), plus un par arbitrage récent.

## À savoir

- **Assistant « appareil de confiance »** (post-login, SPA Angular) : `_dismiss_trusted_device_interstitial()` le franchit en 2 écrans (« Plus tard » = ne pas enrôler, puis « Continuer »). Sans le 1er clic, la page reste sur l'IdP SAML (`/auth`) et la détection de session timeoute.
- **Sortie = 2 PDF, pas CSV** : le fetch imprime chaque page (CDP `printToPDF`, requis en headed) ; opérations, positions et solde sont extraits ensuite par pdfplumber. Les CSV ne sont qu'un secours legacy (collecte manuelle).
- **Arbitrages** : la liste de l'historique ne donne que le fonds source ; la répartition (« Depuis le » / « Vers le ») ne s'affiche qu'au clic sur la ligne, à URL inchangée. Le fetch imprime ce détail pour les arbitrages réalisés dans la fenêtre `max_days_back` (`Arbitrage AAAA-MM-JJ - Natixis Interépargne.pdf` ; date prise à « Date de la demande » sur la page) ; le formatage en tire −montant au fonds source et +montant à chaque fonds cible (@Arbitrage titres, somme nulle) et retire la ligne de l'historique. Sans détail lisible, cette ligne reste à 0,00 avec le montant dans le libellé, et l'import l'avertit.
- **Nombre de fonds dynamique** : dépend de l'allocation du salarié ; le parsing détecte chaque ligne de fonds, aucun nombre figé.
