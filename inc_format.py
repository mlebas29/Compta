#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
inc_format.py - Fonctions communes pour les formatteurs de sites

Fournit les utilitaires partagés par tous les cpt_*_format.py
"""

import os
import re
import sys
import zipfile
from pathlib import Path
from datetime import datetime, timedelta
import inc_config_init  # noqa: F401  — auto-création des fichiers config user manquants
import inc_categorize

# Flag TNR — positionné par cpt_update.py --TNR, jamais par variable d'environnement
TNR_MODE = False


def base_dir():
    """Racine du clone (où vivent config_accounts.json, config.ini, logs/…).

    #86 : les `cpt_format_<SITE>.py` doivent lire la config via cette racine, pas
    via `Path(__file__).parent` (= dossier du code → faux en sandbox TNR où le
    code est symlinké, et faux pour un module `custom/`). N'importe PAS `inc_mode`
    (éviterait le cycle inc_mode→inc_bootstrap→patch→cpt_format→inc_format) :
    `inc_format.py` est lui-même à la racine du clone, d'où `Path(__file__)`.
    Respecte l'override `COMPTA_BASE_DIR` (sandbox TNR, install custom).
    """
    env = os.environ.get('COMPTA_BASE_DIR')
    if env:
        return Path(env)
    return Path(__file__).resolve().parent


class _LazyStr:
    """Chaîne résolue paresseusement, au PREMIER usage réel (pas à l'import).

    But (#67) : `require_account` ne doit pas lever de `ValueError` au chargement
    d'un module `cpt_format_<SITE>.py` quand `config_accounts.json` est incomplet
    — sinon le module devient inimportable (cascade via `inc_bootstrap`, GUI,
    `get_all_site_descriptions`…). Avec ce proxy, l'erreur ne surgit qu'au moment
    où le compte est réellement utilisé (formatage du site).

    Se comporte comme une `str` : f-strings, `==`, clés de dict, méthodes
    (`rsplit`, `strip`…), concaténation. Construit via `lazy(callable)`.
    """
    __slots__ = ("_fn", "_cache")

    def __init__(self, fn):
        self._fn = fn
        self._cache = None

    def _value(self):
        if self._cache is None:
            self._cache = self._fn()
        return self._cache

    def __str__(self):
        return self._value()

    def __repr__(self):
        return repr(self._value())

    def __format__(self, spec):
        return format(self._value(), spec)

    def __eq__(self, other):
        return self._value() == other

    def __ne__(self, other):
        return self._value() != other

    def __hash__(self):
        return hash(self._value())

    def __contains__(self, item):
        return item in self._value()

    def __bool__(self):
        return bool(self._value())

    def __add__(self, other):
        return self._value() + other

    def __radd__(self, other):
        return other + self._value()

    def __getattr__(self, name):
        # _fn/_cache sont en __slots__ → jamais ici ; on forwarde les méthodes str.
        return getattr(self._value(), name)


def lazy(fn):
    """Construit une chaîne paresseuse (`_LazyStr`) à partir d'un callable nullaire."""
    return _LazyStr(fn)


def require_account(accounts, keyword, site, ignorecase=False):
    """Référence **paresseuse** vers un compte trouvé par mot-clé (#67).

    Retourne un proxy chaîne qui se résout au 1ᵉʳ usage réel : recherche du compte
    dans `accounts`, `ValueError` si absent. Déféré pour ne PAS planter à l'import
    quand `config_accounts.json` est incomplet (cf. `_LazyStr`).

    Args:
        accounts: liste de noms de comptes (str)
        keyword: mot-clé à chercher (ex: 'Titres', 'EUR')
        site: nom du site pour le message d'erreur (ex: 'BB')
        ignorecase: recherche insensible à la casse
    """
    def _resolve():
        if ignorecase:
            kw = keyword.lower()
            val = next((n for n in accounts if kw in n.lower()), None)
        else:
            val = next((n for n in accounts if keyword in n), None)
        if val is None:
            raise ValueError(
                f'config_accounts.json [{site}] : aucun compte contenant "{keyword}"')
        return val
    return lazy(_resolve)


def site_name_from_file(filepath):
    """Extrait le nom du site depuis le chemin du script appelant.

    Usage :
        SITE = site_name_from_file(__file__)  # 'BB', 'SG', 'BTC', etc.
    Gère les prefixes cpt_format_ et cpt_fetch_.
    """
    stem = Path(filepath).stem
    for prefix in ('cpt_format_', 'cpt_fetch_'):
        if stem.startswith(prefix):
            return stem[len(prefix):]
    return stem


_SITE_MODULE_CACHE = {}


def _get_site_module(site_name):
    """Importe (avec cache) le module cpt_format_<site>. Retourne None si absent."""
    if site_name in _SITE_MODULE_CACHE:
        return _SITE_MODULE_CACHE[site_name]
    import importlib
    try:
        module = importlib.import_module(f'cpt_format_{site_name}')
    except ImportError:
        module = None
    _SITE_MODULE_CACHE[site_name] = module
    return module


_BROWSER_FETCHER_RE = re.compile(r'class\s+\w+\s*\(\s*BaseFetcher\s*\)')


def is_browser_fetcher(site_name, base_dir):
    """Vrai si `cpt_fetch_<site>.py` définit un `BaseFetcher` (fetcher NAVIGATEUR
    → 2FA techniquement possible) ; faux si script-style (API/RPC) ou sans
    collecteur. Détecté par la SOURCE (déclaration `class …(BaseFetcher)`), sans
    importer le module — les fetchers tournent en sous-processus, et l'import
    tirerait Playwright. Cherché en PUB (`base_dir`) puis dans `custom/`.

    Source unique du tiérage collecte (`cpt_fetch`) et du périmètre `tnr_fetch`.
    """
    root = Path(base_dir)
    for d in (root, root / 'custom'):
        p = d / f'cpt_fetch_{site_name}.py'
        if p.exists():
            try:
                return bool(_BROWSER_FETCHER_RE.search(p.read_text(encoding='utf-8')))
            except OSError:
                return False
    return False


def get_expected_files(site_name):
    """Retourne la liste des patterns (fichier, matching, cardinalité) attendus
    dans dropbox/<site>/, déclarée par le module cpt_format_<site>.py via sa
    variable EXPECTED_FILES. Liste vide si site inconnu ou pas de déclaration.
    """
    module = _get_site_module(site_name)
    return getattr(module, 'EXPECTED_FILES', []) if module else []


def get_site_description(site_name):
    """Retourne la description GUI du site, déclarée par le module
    cpt_format_<site>.py via sa variable DESCRIPTION. None si absent.
    """
    module = _get_site_module(site_name)
    return getattr(module, 'DESCRIPTION', None) if module else None


def get_max_accounts(site_name):
    """Retourne le nombre maximum de comptes pour ce site, déclaré par le
    module cpt_format_<site>.py via sa variable MAX_ACCOUNTS. None si pas
    de limite (= illimité).
    """
    module = _get_site_module(site_name)
    return getattr(module, 'MAX_ACCOUNTS', None) if module else None


def get_account_fields(site_name):
    """Retourne les champs conditionnels de création de compte pour ce site,
    déclarés par le module cpt_format_<site>.py via sa variable ACCOUNT_FIELDS
    (liste de tuples `(label, clé, widget, options)`, même forme que les branches
    publiques de `gui_accounts._site_account_fields`). Liste vide si site inconnu
    ou pas de déclaration.

    Comble le trou d'extensibilité GUI : un site **custom** (privé) peut ainsi
    déclarer ses champs de compte sans qu'aucun nom de site privé n'apparaisse
    dans le code public (cf. doctrine anonymisation).
    """
    module = _get_site_module(site_name)
    return getattr(module, 'ACCOUNT_FIELDS', []) if module else []


def get_calculated_accounts(accounts_config=None):
    """Ensemble des comptes « calculés » — AUCUN relevé attendu dans la collecte (#141).

    Un compte de cet ensemble, s'il atteint `generate_missing_soldes` sans #Solde
    fourni, reçoit « Σ Solde calculé » (normal) ; un compte HORS de l'ensemble reçoit
    « ⚠ Solde calculé » + un message d'import (relevé attendu mais absent).

    Deux sources agrégées (cf. doctrine A, #141) — la taxonomie se répartit selon QUI
    sait, `update`/`inc_format` étant l'agrégateur :
      - **site sans `cpt_fetch_<SITE>`** (ex. `N/A` : Espèces, Créances, avoirs manuels)
        → aucune collecte possible, donc TOUS ses comptes sont calculés ;
      - **site collecté** déclarant des exceptions via le hook optionnel
        `cpt_format_<SITE>.get_calculated_accounts(accounts)` (seul cas que l'agrégateur
        ne peut pas déduire : un compte collecté-mais-calculé est indiscernable d'un
        relevé manquant). Le hook reçoit la liste des comptes du site (dicts
        config_accounts) et rend le sous-ensemble calculé, résolu PAR RÔLE (jamais un
        nom perso en dur — cf. anonymisation). Sites publics : rôle générique (ex.
        « Réserve ») ; sites privés : déclaration dans `custom/cpt_format_<SITE>`.

    Retourne un set de noms de comptes (peut être vide).
    """
    import inc_mode
    from inc_config_io import read_accounts_json
    base = inc_mode.get_base_dir()
    if accounts_config is None:
        path = base / 'config_accounts.json'
        accounts_config = read_accounts_json(path) if path.exists() else {}

    calc = set()
    for site, data in accounts_config.items():
        # config_accounts.json peut porter des clés top-level NON-site (transfer_pairs).
        if not isinstance(data, dict):
            continue
        accounts = data.get('accounts', [])
        has_fetch = ((base / f'cpt_fetch_{site}.py').exists()
                     or (base / 'custom' / f'cpt_fetch_{site}.py').exists())
        if not has_fetch:
            calc.update(a['name'] for a in accounts if 'name' in a)
            continue
        module = _get_site_module(site)
        hook = getattr(module, 'get_calculated_accounts', None) if module else None
        if callable(hook):
            try:
                calc.update(hook(accounts))
            except Exception:
                pass  # un format qui rate sa déclaration ne doit pas casser l'import
    return calc


def get_all_site_descriptions():
    """Aggrège les DESCRIPTION de tous les cpt_fetch_*.py (PUB + custom/).

    Extraction par regex (lecture texte) plutôt qu'import : évite de déclencher
    les imports lourds (playwright, etc.) au module-level. Le site reste
    visible dans la liste GUI même si une dépendance fetcher manque.

    Source unique : DESCRIPTION = \"\"\"...\"\"\" au top-level de cpt_fetch_<SITE>.py.
    MANUEL (saisie manuelle, sans collecte ni affichage GUI — caché) n'a PAS de
    cpt_fetch_MANUEL.py ni de DESCRIPTION ; il est exclu du check de cohérence
    des descriptions (cf. cpt_gui) et documenté dans docs/site_MANUEL.md. #140
    """
    import re
    import inc_mode
    base = inc_mode.get_base_dir()
    pattern = re.compile(r'^DESCRIPTION\s*=\s*"""(.*?)"""', re.DOTALL | re.MULTILINE)
    descs = {}
    for d in (base, base / 'custom'):
        if not d.is_dir():
            continue
        for f in sorted(d.glob('cpt_fetch_*.py')):
            site = f.stem[len('cpt_fetch_'):]
            if site in descs:
                continue  # PUB prioritaire, custom/ ne ré-écrase pas
            try:
                m = pattern.search(f.read_text(encoding='utf-8'))
                if m:
                    descs[site] = m.group(1)
            except Exception:
                continue
    return descs


def get_file_date(filepath):
    """Date de modification du fichier source, formatée DD/MM/YYYY.

    Proxy pour la date de collecte (fetch) : le fetcher crée/télécharge
    le fichier au moment de la collecte, donc mtime ≈ date du fetch.
    """
    mtime = os.path.getmtime(filepath)
    return datetime.fromtimestamp(mtime).strftime('%d/%m/%Y')


def parse_french_date_from_iso(iso_date):
    """Convertit une date ISO en format français DD/MM/YYYY.

    Args:
        iso_date: Date au format 'YYYY-MM-DD HH:MM:SS' ou 'YYYY-MM-DD'

    Returns:
        Date au format 'DD/MM/YYYY' ou la valeur originale si parsing échoue
    """
    try:
        dt = datetime.strptime(iso_date, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        try:
            dt = datetime.strptime(iso_date, '%Y-%m-%d')
        except ValueError:
            return iso_date
    return dt.strftime('%d/%m/%Y')


def filter_ops_by_date(operations, max_days_back, verbose=False, site_name=None, logger=None):
    """Filtre les opérations par date (garde les N derniers jours).

    Args:
        operations: Liste de tuples (date en position 0, format DD/MM/YYYY)
        max_days_back: Nombre de jours max depuis aujourd'hui
        verbose: Mode verbose
        site_name: Nom du site pour les logs
        logger: Logger optionnel

    Returns:
        Liste filtrée de tuples
    """
    # TNR désactive le filtrage (dates de test fixes, sinon exclues après max_days_back)
    if TNR_MODE or not max_days_back or not operations:
        return operations

    cutoff_date = datetime.now() - timedelta(days=max_days_back)
    filtered = []

    for op in operations:
        try:
            date_str = op[0]  # Date en position 0
            op_date = datetime.strptime(date_str, '%d/%m/%Y')
            if op_date >= cutoff_date:
                filtered.append(op)
        except (ValueError, IndexError):
            # Garder les lignes sans date valide (ex: #Solde ajouté après)
            filtered.append(op)

    if len(filtered) != len(operations):
        msg = f"Filtrage date: {len(operations)} → {len(filtered)} opérations"
        if logger:
            logger.verbose(msg)
        elif verbose and site_name:
            print(f"[{site_name}] {msg}", file=sys.stderr)

    return filtered


def _validate_file(f, site_name, logger=None):
    """Vérifie l'intégrité d'un fichier avant traitement.

    Returns:
        True si le fichier est valide, False si dégradé (warning émis).
    """
    name = f.name

    def _warn(msg):
        if logger:
            logger.warning(f"{name}: {msg}")
        else:
            tag = site_name or 'FORMAT'
            print(f"⚠ [{tag}] {name}: {msg}", file=sys.stderr)

    # Fichier vide (toutes extensions)
    if f.stat().st_size == 0:
        _warn("fichier vide (0 octets)")
        return False

    suffix = f.suffix.lower()

    # PDF : magic bytes %PDF
    if suffix == '.pdf':
        try:
            header = f.read_bytes()[:4]
            if header != b'%PDF':
                _warn("PDF corrompu")
                return False
        except Exception:
            pass

    # ZIP : intégrité + contenu non vide
    elif suffix == '.zip':
        if not zipfile.is_zipfile(f):
            _warn("ZIP corrompu")
            return False
        try:
            with zipfile.ZipFile(f) as zf:
                if not zf.namelist():
                    _warn("ZIP vide")
                    return False
        except zipfile.BadZipFile:
            _warn("ZIP corrompu")
            return False

    # XLSX : ouverture openpyxl
    elif suffix == '.xlsx':
        try:
            import openpyxl
            openpyxl.load_workbook(f, read_only=True, data_only=True).close()
        except Exception:
            _warn("XLSX corrompu")
            return False

    return True


def process_files(site_dir, handlers, verbose=False, site_name=None, logger=None,
                  dedup_across_files=False):
    """Boucle générique sur les fichiers d'un répertoire site.

    Args:
        site_dir: Répertoire à scanner (Path ou str)
        handlers: Liste de tuples (pattern, fonction, cible)
            - pattern: glob pattern (ex: '*.pdf', '*.PDF')
            - fonction: callable qui prend un Path et retourne une liste
            - cible: 'ops' pour opérations, 'pos' pour positions
        verbose: Mode verbose
        site_name: Nom du site pour les logs (optionnel)
        logger: Logger optionnel
        dedup_across_files: pour un site dont plusieurs fichiers d'opérations
            peuvent se recouvrir (rapports de périodes chevauchantes) : une ligne
            répétée dans un même fichier est gardée, répétée d'un fichier à
            l'autre elle n'est gardée qu'une fois (cf. deduplicate_cross_file_ops)

    Returns:
        tuple: (operations, positions) - listes de tuples

    Exemple:
        handlers = [
            ('*.pdf', process_pdf, 'ops'),
            ('*.csv', process_csv, 'ops'),
            ('positions*.csv', process_positions, 'pos'),
        ]
        ops, pos = process_files(site_dir, handlers, verbose=True)
    """
    site_dir = Path(site_dir)
    all_ops = []
    all_pos = []
    ops_by_file = {}  # dedup_across_files : opérations groupées par fichier
    processed_files = set()

    for pattern, func, target in handlers:
        for f in site_dir.glob(pattern):
            # Skip fichiers déjà formatés ou déjà traités par un autre pattern
            if '_formatted' in f.name or '_temp' in f.name:
                continue
            # Clé (fichier, fonction) : permet au même fichier d'être traité
            # par des handlers différents (ex: PDF → ops ET pos)
            process_key = (f, func)
            if process_key in processed_files:
                continue
            processed_files.add(process_key)

            if not _validate_file(f, site_name, logger):
                continue

            try:
                if logger:
                    logger.verbose(f"{pattern}: {f.name}")
                elif verbose and site_name:
                    print(f"[{site_name}] {pattern}: {f.name}", file=sys.stderr)

                result = func(f)

                # Convertir les lignes CSV en tuples si nécessaire
                tuples = []
                for item in result:
                    if isinstance(item, str):
                        fields = item.split(';')
                        tuples.append(tuple(fields))
                    elif isinstance(item, (list, tuple)):
                        tuples.append(tuple(item))
                    else:
                        tuples.append(item)

                # Ajouter à la bonne liste
                if target == 'ops' and dedup_across_files:
                    ops_by_file.setdefault(f.name, []).extend(tuples)
                elif target == 'ops':
                    all_ops.extend(tuples)
                else:
                    all_pos.extend(tuples)

            except Exception as e:
                if logger:
                    logger.warning(f"Erreur {f.name}: {e}")
                else:
                    print(f"⚠ [{site_name or 'FORMAT'}] Erreur {f.name}: {e}", file=sys.stderr)

    if ops_by_file:
        all_ops.extend(deduplicate_cross_file_ops(ops_by_file, site_name, logger))

    # Filtrage par date centralisé (si configuré pour ce site)
    if site_name:
        config_file = base_dir() / 'config.ini'
        max_days_back = inc_categorize.get_max_days_back_from_config(config_file, site_name)
        if max_days_back:
            all_ops = filter_ops_by_date(all_ops, max_days_back, verbose, site_name, logger)

    return all_ops, all_pos


def deduplicate_cross_file_ops(ops_by_file, site_name=None, logger=None):
    """Fusionne les opérations de plusieurs fichiers qui peuvent se recouvrir.

    Une ligne répétée DANS un fichier est une vraie répétition (deux achats
    identiques le même jour) : gardée. Une ligne présente dans PLUSIEURS fichiers
    vient du recouvrement des périodes : gardée autant de fois que dans le fichier
    qui la contient le plus, une seule source par ligne. La déduplication de
    l'import ne compare ensuite qu'au classeur, jamais les lignes entre elles.

    Args:
        ops_by_file: dict {nom de fichier: [tuples]}
    Returns:
        list: opérations fusionnées
    """
    counts = {}  # ligne -> {fichier: occurrences}
    for fname, lines in ops_by_file.items():
        for line in lines:
            d = counts.setdefault(line, {})
            d[fname] = d.get(fname, 0) + 1

    # Ligne partagée : le fichier qui en a le plus est son seul fournisseur
    owner = {line: max(fmap, key=fmap.get) for line, fmap in counts.items() if len(fmap) > 1}

    result = []
    n_dedup = 0
    for fname, lines in ops_by_file.items():
        for line in lines:
            if line in owner and owner[line] != fname:
                n_dedup += 1
            else:
                result.append(line)

    if n_dedup:
        msg = (f"[{site_name or 'FORMAT'}] {len(ops_by_file)} fichiers qui se recouvrent : "
               f"{n_dedup} opération(s) en double d'un fichier à l'autre ignorée(s)")
        if logger:
            logger.warning(msg)
        else:
            print(f"⚠ {msg}", file=sys.stderr)
    return result


def lines_to_tuples(lines, expected_fields=None):
    """Convertit des lignes CSV en tuples.

    Args:
        lines: Liste de str (lignes CSV) ou tuples
        expected_fields: Nombre de champs attendus (filtre les autres)

    Returns:
        Liste de tuples
    """
    result = []
    for item in lines:
        if isinstance(item, str):
            fields = tuple(item.split(';'))
        else:
            fields = tuple(item)

        if expected_fields is None or len(fields) == expected_fields:
            result.append(fields)
    return result


def log_csv_debug(site_name, operations, positions, logger=None):
    """Écrit les tuples en CSV pour debug.

    Fichiers créés dans logs/debug/:
    - {site}_ops_debug.csv (opérations 10 champs)
    - {site}_pos_debug.csv (positions 5 champs)

    Args:
        site_name: Nom du site (ex: 'BB', 'SG', 'KRAKEN')
        operations: Liste de tuples opérations (10 champs)
        positions: Liste de tuples positions (5 champs)
        logger: Logger optionnel pour messages verbose
    """
    debug_dir = base_dir() / 'logs' / 'debug'
    debug_dir.mkdir(parents=True, exist_ok=True)

    # Opérations
    if operations:
        ops_file = debug_dir / f'{site_name}_ops_debug.csv'
        with open(ops_file, 'w', encoding='utf-8') as f:
            f.write('Date;Libellé;Montant;Devise;Equiv;Réf;Catégorie;Compte;Sous-compte;Commentaire\n')
            for op in operations:
                f.write(';'.join(str(x) for x in op) + '\n')
        if logger:
            logger.verbose(f"Debug CSV: {ops_file}")

    # Positions
    if positions:
        pos_file = debug_dir / f'{site_name}_pos_debug.csv'
        with open(pos_file, 'w', encoding='utf-8') as f:
            f.write('Date;Ligne;Montant;Compte;Sous-compte\n')
            for pos in positions:
                f.write(';'.join(str(x) for x in pos) + '\n')
        if logger:
            logger.verbose(f"Debug CSV: {pos_file}")


def cli_main(format_site_func):
    """Point d'entrée CLI générique pour les formatteurs.

    Usage dans chaque formatteur:
        if __name__ == '__main__':
            from inc_format import cli_main
            cli_main(format_site)
    """
    from inc_logging import Logger

    import sys
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('.')
    site_dir = path if path.is_dir() else path.parent

    # Extraire le nom du site depuis le nom du module appelant
    import inspect
    caller = inspect.stack()[1]
    module_name = Path(caller.filename).stem  # ex: cpt_format_BB
    site_name = module_name.replace('cpt_format_', '') if 'cpt_format_' in module_name else 'FORMAT'

    logger = Logger(site_name, verbose=True)
    ops, pos = format_site_func(site_dir, verbose=True, logger=logger)
    for op in ops:
        print(';'.join(str(x) for x in op))
    for p in pos:
        print(';'.join(str(x) for x in p), file=sys.stderr)


def verify_dropbox_files(site_dir, site_name):
    """Vérifie les fichiers dropbox contre le profil attendu.

    Args:
        site_dir: Répertoire dropbox/SITE/ (Path ou str)
        site_name: Nom du site (ex: 'SG', 'DEGIRO')

    Returns:
        Liste de warnings (strings). Liste vide si tout est OK.
    """
    import fnmatch
    import os
    site_dir = Path(site_dir)
    warnings = []

    # Contexte test → pas de vérification (patterns prod ≠ fichiers test)
    if TNR_MODE or 'test_data' in str(site_dir) or '/tnr/' in str(site_dir):
        return warnings

    patterns = get_expected_files(site_name)
    # Site non configuré ou MANUEL → pas de vérification
    if not patterns:
        return warnings

    # Lister tous les fichiers présents (ignorer _temp, _formatted)
    all_files = [f.name for f in site_dir.iterdir()
                 if f.is_file() and '_temp' not in f.name and '_formatted' not in f.name]

    # Pour chaque pattern, trouver les fichiers qui matchent
    pattern_matches = {}  # pattern -> liste de fichiers
    matched_files = set()

    for pattern, matching, cardinality in patterns:
        matches = []
        for filename in all_files:
            if matching == 'exact':
                if filename == pattern:
                    matches.append(filename)
            else:  # glob
                if fnmatch.fnmatch(filename, pattern):
                    matches.append(filename)

        pattern_matches[pattern] = matches
        matched_files.update(matches)

    # 1. Fichiers intrus (ne matchent aucun pattern)
    for filename in all_files:
        if filename not in matched_files:
            warnings.append(f"[{site_name}] Fichier inattendu: {filename}")

    # 2. Fichiers manquants (cardinalité 1 ou 1+ sans match)
    for pattern, matching, cardinality in patterns:
        matches = pattern_matches[pattern]
        if cardinality in ('1', '1+') and len(matches) == 0:
            warnings.append(f"[{site_name}] Fichier manquant: {pattern}")

    # 3. Surnuméraires (cardinalité 1 ou 0-1 avec plusieurs matches)
    for pattern, matching, cardinality in patterns:
        matches = pattern_matches[pattern]
        if cardinality in ('1', '0-1') and len(matches) > 1:
            files_list = ', '.join(sorted(matches))
            warnings.append(f"[{site_name}] Plusieurs fichiers pour {pattern}: {files_list}")

    return warnings


def select_file_for_pattern(site_dir, pattern, matching, files):
    """Sélectionne un fichier parmi plusieurs (le plus récent).

    Args:
        site_dir: Répertoire dropbox/SITE/ (Path)
        pattern: Le pattern concerné
        matching: 'exact' ou 'glob'
        files: Liste des fichiers matchant le pattern

    Returns:
        Le fichier sélectionné (le plus récent par mtime)
    """
    site_dir = Path(site_dir)
    if len(files) <= 1:
        return files[0] if files else None

    # Sélectionner le plus récent
    files_with_mtime = [(f, (site_dir / f).stat().st_mtime) for f in files]
    files_with_mtime.sort(key=lambda x: x[1], reverse=True)
    return files_with_mtime[0][0]
