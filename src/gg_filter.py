"""Filtro determinístico de defesa em profundidade para garantir:
1. ZERO boy groups e solistas masculinos (mesmo se a IA falhar, alucinar ou
   estiver desligada — ex: Stray Kids, BTS, SEVENTEEN, NCT, ENHYPEN etc.);
2. ZERO "fofoca tosca coreana" (brand reputation, reação de netizens sobre
   roupa/aparência, rumor de namoro sem substância, listas clickbait).

A lista de bloqueio funciona em conjunto com o prompt estrito da IA em `ai.py`:
- antes da IA: economiza tokens descartando boy groups e fofoca óbvia;
- depois da IA: rede de segurança rígida sobre `item.group`, `item.title` e `item.summary`.
"""
import re

from models import normalize_group_name

# Boy groups e solistas masculinos conhecidos de K-pop (4ª/5ª/3ª/2ª geração + solos)
BOY_GROUPS_AND_MALE_SOLOISTS = {
    # 3ª/4ª/5ª geração (principais)
    "bts", "bangtan", "straykids", "skz", "seventeen", "svt", "nct", "nct127",
    "nctdream", "nctwish", "nctu", "wayv", "exo", "enhypen", "txt",
    "tomorrowxtogether", "ateez", "riize", "zerobaseone", "zb1", "tws",
    "boynextdoor", "bnd", "treasure", "theboyz", "tbz", "p1harmony", "cravity",
    "xikers", "cortis", "kickflip", "nexz", "andteam", "team", "plave",
    "evnne", "tempest", "drippin", "wei", "cix", "ab6ix", "verivery", "oneus",
    "ace", "epex", "tnx", "thenewSix", "atbo", "8turn", "ampersandone",
    "allhours", "nowadays", "nctdojajejung", "superm", "got7", "monstax",
    "astro", "btob", "sf9", "pentagon", "winner", "ikon", "victon", "goldenchild",
    "onf", "onlyoneof", "kingdom", "omegaX", "justb", "mirae", "ciipher",
    "bae173", "dkz", "ghost9", "lun8", "xdinaryheroes", "day6", "cnblue",
    "ftisland", "nflying", "onewe", "lucy", "therose",
    # 2ª geração / veteranos
    "shinee", "bigbang", "superjunior", "suju", "tvxq", "dbsk", "2pm", "2am",
    "infinite", "highlight", "beast", "vixx", "b1a4", "nuest", "bap", "blockb",
    "teentop", "ukiss", "shinhwa", "ss501", "wannaone", "x1", "jbj",
    # Solistas masculinos e integrantes masculinos muito citados
    "jungkook", "jimin", "suga", "agustd", "jhope", "jin", "taehyung",
    "gdragon", "taeyang", "daesung", "baekhyun", "kai", "suho", "chanyeol",
    "sehun", "chen", "xiumin", "dohkyungsoo", "taemin", "key", "minho", "onew",
    "bangchan", "leeknow", "changbin", "hyunjin", "hanjisung", "felix",
    "seungmin", "jeongin", "mingyu", "woozi", "hoshi", "scoups", "jeonghan",
    "wonwoo", "vernon", "dk", "seungkwan", "the8", "jun", "dino", "joshua",
    "taeyong", "jaehyun", "doyoung", "marklee", "haechan", "ten", "yuta",
    "jungwoo", "johnny", "jaemin", "jeno", "renjun", "chenle", "jisung",
    "yeonjun", "soobin", "beomgyu", "taehyun", "hueningkai", "heeseung",
    "sunghoon", "jay", "jake", "sunoo", "jungwon", "niki", "hongjoong",
    "seonghwa", "yunho", "yeosang", "san", "mingi", "wooyoung", "jongho",
    "chaeunwoo", "kangdaniel", "woodz", "wonho", "bambam", "jacksonwang",
    "marktuan", "jinyoung", "yugyeom", "youngjae", "jayb", "jaypark", "zico",
    "crush", "dean", "dprian", "psy", "rain", "ericnam", "henry", "kyuhyun",
    "ryeowook", "yesung", "kimjaehwan", "hasungwoon", "ongseongwu", "parkjihoon",
    "baejinyoung", "kimwooseok", "leejinhyuk", "hanseungwoo", "jeongsewoon",
    "kimseonho", "rowoon", "hwangminhyun", "ren", "baekho", "seungri", "top",
    "imhero", "limyoungwoong", "leemujin", "10cm", "akmu", "paulkim",
}

# Padrões com fronteira de palavra pra pegar menções no título (case-insensitive)
_BOY_GROUP_TITLE_PATTERNS = [
    re.compile(
        r"\b(?:"
        r"stray\s*kids|skz|bts|bangtan|seventeen|nct(?:\s*(?:127|dream|wish|u))?|wayv|"
        r"exo|enhypen|tomorrow\s*x\s*together|\btxt\b|ateez|riize|zerobaseone|\bzb1\b|"
        r"\btws\b|boynextdoor|treasure|the\s*boyz|p1harmony|cravity|xikers|cortis|"
        r"kickflip|nexz|&team|plave|evnne|tempest|drippin|ab6ix|verivery|oneus|"
        r"got7|monsta\s*x|astro|btob|sf9|pentagon|winner|ikon|shinee|bigbang|"
        r"super\s*junior|tvxq|2pm|infinite|highlight|vixx|b1a4|nu'?est|day6|"
        r"xdinary\s*heroes|cnblue|n\.flying|wanna\s*one|"
        r"jungkook|jimin|suga|agust\s*d|j-?hope|g-?dragon|taeyang|baekhyun|"
        r"taemin|bang\s*chan|hyunjin|cha\s*eun-?woo|kang\s*daniel|jackson\s*wang|"
        r"bambam|jay\s*park|zico|woodz|wonho|dpr\s*ian|yeonjun|heeseung|mingyu|"
        r"taeyong|jaehyun|doyoung|lim\s*young\s*woong|boy\s*group"
        r")\b",
        re.IGNORECASE,
    )
]

# Girl groups conhecidos (whitelist pra resolver casos ambíguos e fallback seguro)
KNOWN_GIRL_GROUPS = {
    "ive", "aespa", "lesserafim", "newjeans", "njz", "illit", "twice",
    "blackpink", "redvelvet", "itzy", "nmixx", "gidle", "idle", "stayc",
    "kissoflife", "kiof", "babymonster", "baemon", "meovv", "izna", "kiiikiii",
    "hearts2hearts", "h2h", "triples", "artms", "loossemble", "loona",
    "fromis9", "ohmygirl", "dreamcatcher", "mamamoo", "viviz", "gfriend",
    "kep1er", "fiftyfifty", "billlie", "unis", "rescence", "rescene",
    "youngposse", "qwer", "badvillain", "katseye", "xg", "niziu", "vcha",
    "girlset", "saymyname", "madein", "lightsum", "purplekiss", "wooah",
    "everglow", "weeekly", "cherrybullet", "rocketpunch", "wjsn", "cosmicgirls",
    "girlsgeneration", "snsd", "apink", "kara", "2ne1", "wonderGirls", "tara",
    "sistar", "exid", "aoa", "f(x)", "fx", "missa", "bravegirls", "bbgirls",
    "lovelyz", "april", "gugudan", "wekiMeki", "momoland", "izone", "ioi",
    "clC", "clc", "pristin", "afterschool", "orangecaramel", "4minute",
    "girlsday", "brownEyedGirls", "davichi", "bol4", "h1key", "tri.be",
    "tribe", "cignature", "ichillin", "limelight", "lapillus", "classy",
    "mimiirose", "csr", "adya", "primrose", "geenius", "candyshop", "vvs",
    "hitgs", "ifeye", "uspeer", "atheart", "babyDontCry", "babydontcry",
}
KNOWN_GIRL_GROUPS_NORM = {normalize_group_name(g) for g in KNOWN_GIRL_GROUPS}

# Padrões de "fofoca tosca coreana" / clickbait vazio que a usuária NÃO quer ler
TOSCA_GOSSIP_RE = re.compile(
    r"(?:"
    r"brand\s+reputation|reputa[çc][ãa]o\s+de\s+marca|"
    r"netizens?\s+(?:react|criticiz|slam|blast|praise|gush|divide|accuse|call\s+out|are\s+shocked|cannot\s+believe|go\s+wild)|"
    r"k-?netz?\s+(?:react|criticiz|slam|blast)|"
    r"airport\s+fashion|look\s+de\s+aeroporto|"
    r"plastic\s+surgery|cirurgia\s+pl[áa]stica|"
    r"dating\s+rumor|rumor(?:es)?\s+de\s+namoro|"
    r"wardrobe\s+malfunction|body\s+sham|weight\s+loss|weight\s+gain|"
    r"sparks?\s+dating|caught\s+smoking|alleged\s+attitude|"
    r"visuals?\s+go\s+viral|leaves?\s+fans\s+speechless|breaks?\s+the\s+internet|"
    r"top\s+\d+\s+(?:most\s+beautiful|hottest|prettiest)"
    r")",
    re.IGNORECASE,
)


def is_boy_group_name(name):
    """Retorna True se `name` corresponder a um boy group ou solista masculino."""
    norm = normalize_group_name(name)
    if not norm:
        return False
    return norm in BOY_GROUPS_AND_MALE_SOLOISTS


def mentions_boy_group(text):
    """Retorna True se o texto menciona explicitamente algum boy group/solista masculino."""
    if not text:
        return False
    return any(pat.search(text) for pat in _BOY_GROUP_TITLE_PATTERNS)


def is_known_girl_group(name):
    norm = normalize_group_name(name)
    return bool(norm and norm in KNOWN_GIRL_GROUPS_NORM)


def is_tosca_gossip(title, summary=""):
    """Retorna True se parecer fofoca tosca coreana / clickbait de netizens."""
    haystack = f"{title or ''} {summary or ''}"
    return bool(TOSCA_GOSSIP_RE.search(haystack))


def should_reject_item(group_name, title, summary="", allow_if_favorite=False):
    """Decisão determinística de bloqueio (defesa em profundidade):
    - SEMPRE bloqueia se o grupo identificado for boy group/solista masculino;
    - SEMPRE bloqueia fofoca tosca coreana;
    - Se o título mencionar boy group e o grupo identificado NÃO for um girl group
      conhecido nem favorito explícito, bloqueia (evita vazamento tipo Stray Kids!).
    """
    if is_boy_group_name(group_name):
        return True
    if is_tosca_gossip(title, summary):
        return True
    if mentions_boy_group(title):
        if not (allow_if_favorite or is_known_girl_group(group_name)):
            return True
    return False
