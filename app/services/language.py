"""Unicode NFC, Hinglish/Hindi script detection, aliases, and affect service (M3-language)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Literal

from app.schemas.api import AffectTag, LanguageMode

_DEVANAGARI_WORD_RE = re.compile(r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_LATIN_ALPHA_RE = re.compile(r"[A-Za-z]+")
_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
_TOKEN_SCAN_RE = re.compile(
    r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+|[A-Za-z0-9]+"
)

# Canonical cross-script bidirectional equivalence groups:
# Each entry maps all Romanized and Devanagari variants of a concept to the full group
# so both scripts (and common Hinglish spelling variants) resolve identically.
_EQUIVALENCE_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # Kinship & people
    (("nani",), ("नानी",)),
    (("nana",), ("नाना",)),
    (("dadi",), ("दादी",)),
    (("dada",), ("दादा",)),
    (("maa", "ma"), ("माँ", "मां")),
    (("papa",), ("पापा",)),
    (("pitaji", "pita"), ("पिताजी", "पिता")),
    (("mataji", "mata"), ("माताजी", "माता")),
    (("bhai", "bhaiya"), ("भाई", "भैया")),
    (("behen", "bahan", "didi"), ("बहन", "दीदी")),
    (("chacha",), ("चाचा",)),
    (("chachi",), ("चाची",)),
    (("mama",), ("मामा",)),
    (("mami",), ("मामी",)),
    (("mausi",), ("मौसी",)),
    (("bua",), ("बुआ",)),
    (("beta",), ("बेटा",)),
    (("beti",), ("बेटी",)),
    (("parivar", "parivaar", "family"), ("परिवार",)),
    (("dost", "yaar"), ("दोस्त", "यार")),
    (("mitra",), ("मित्र",)),
    (("guru",), ("गुरु",)),
    # Places & cities
    (("lucknow", "lakhnau"), ("लखनऊ",)),
    (("delhi", "dilli"), ("दिल्ली",)),
    (("mumbai", "bombay"), ("मुंबई", "बंबई")),
    (("kolkata", "calcutta"), ("कोलकाता",)),
    (("varanasi", "banaras", "kashi"), ("वाराणसी", "बनारस", "काशी")),
    (("prayagraj", "allahabad"), ("प्रयागराज", "इलाहाबाद")),
    (("jaipur",), ("जयपुर",)),
    (("patna",), ("पटना",)),
    (("kanpur",), ("कानपुर",)),
    (("agra",), ("आगरा",)),
    (("bhopal",), ("भोपाल",)),
    (("pune",), ("पुणे",)),
    (("indore",), ("इंदौर",)),
    (("chandigarh",), ("चंडीगढ़",)),
    (("amritsar",), ("अमृतसर",)),
    (("shimla",), ("शिमला",)),
    (("dehradun",), ("देहरादून",)),
    (("nainital",), ("नैनीताल",)),
    (("ayodhya",), ("अयोध्या",)),
    (("mathura",), ("मथुरा",)),
    (("haridwar",), ("हरिद्वार",)),
    (("rishikesh",), ("ऋषिकेश",)),
    (("meerut",), ("मेरठ",)),
    (("aligarh",), ("अलीगढ़",)),
    (("gorakhpur",), ("गोरखपुर",)),
    (("bharat", "india"), ("भारत",)),
    # Home, nature, food & sensory cues
    (("ghar", "makaan"), ("घर", "मकान")),
    (("aangan", "angan"), ("आँगन", "आंगन")),
    (("gaon", "gaav"), ("गाँव", "गांव")),
    (("shahar", "shehar"), ("शहर",)),
    (("mohalla",), ("मोहल्ला",)),
    (("gali",), ("गली",)),
    (("bazaar", "bazar"), ("बाज़ार", "बाजार")),
    (("mandir",), ("मंदिर",)),
    (("masjid",), ("मस्जिद",)),
    (("aam",), ("आम",)),
    (("chai",), ("चाय",)),
    (("mithai", "mithaai"), ("मिठाई",)),
    (("laddu", "laddoo"), ("लड्डू",)),
    (("kheer",), ("खीर",)),
    (("jalebi",), ("जलेबी",)),
    (("roti",), ("रोटी",)),
    (("khushbu", "khushboo"), ("खुशबू", "ख़ुशबू")),
    (("barish", "baarish"), ("बारिश",)),
    (("garmi", "garmiyon"), ("गर्मी", "गर्मियों")),
    (("sardi",), ("सर्दी",)),
    (("sawan", "saavan"), ("सावन",)),
    (("bagicha", "bageecha", "baag"), ("बगीचा", "बाग़", "बाग")),
    (("ped",), ("पेड़",)),
    (("nadi",), ("नदी",)),
    (("ganga",), ("गंगा",)),
    (("subah",), ("सुबह",)),
    (("shaam", "sham"), ("शाम",)),
    (("raat",), ("रात",)),
    # Life eras, themes, events & emotions
    (("bachpan",), ("बचपन",)),
    (("jawani", "jawaani"), ("जवानी",)),
    (("school", "skool"), ("स्कूल",)),
    (("college",), ("कॉलेज",)),
    (("shadi", "shaadi", "vivah"), ("शादी", "विवाह")),
    (("naukri", "nokri"), ("नौकरी",)),
    (("kaam",), ("काम",)),
    (("mehnat",), ("मेहनत",)),
    (("sangharsh",), ("संघर्ष",)),
    (("safalta",), ("सफलता",)),
    (("garv",), ("गर्व",)),
    (("kahani", "kahaani"), ("कहानी",)),
    (("kahaniyan", "kahaniyaan"), ("कहानियाँ", "कहानियां")),
    (("yaad", "yad"), ("याद",)),
    (("yaadein", "yadein"), ("यादें",)),
    (("tyohar",), ("त्योहार",)),
    (("diwali",), ("दिवाली", "दीपावली")),
    (("holi",), ("होली",)),
    (("eid",), ("ईद",)),
    (("chhutti", "chutti"), ("छुट्टी",)),
    (("kitab", "kitaab"), ("किताब",)),
    (("chitthi",), ("चिट्ठी",)),
    (("zindagi", "jindagi"), ("ज़िंदगी", "जिंदगी")),
    (("safar",), ("सफ़र", "सफर")),
    (("sapna", "sapne"), ("सपना", "सपने")),
    (("khushi",), ("खुशी", "ख़ुशी")),
    (("pyar", "pyaar"), ("प्यार",)),
    (("hansi",), ("हँसी", "हंसी")),
    (("hospital", "aspatal"), ("अस्पताल",)),
    (("dard",), ("दर्द",)),
    (("dukh",), ("दुख", "दुःख")),
    (("maut",), ("मौत",)),
    (("guzar", "gujar"), ("गुज़र", "गुजर")),
    (("aansu", "ansoo"), ("आँसू", "आंसू")),
    (("mushkil",), ("मुश्किल",)),
    (("pareshani",), ("परेशानी",)),
    (("bahut",), ("बहुत",)),
    (("apni",), ("अपनी",)),
    (("apne",), ("अपने",)),
    (("rehti", "rahti"), ("रहती",)),
    (("rehte", "rahte"), ("रहते",)),
    (("bada",), ("बड़ा",)),
)

# Build fast lookup maps from normalized token -> canonical group index
_ROMAN_TO_GROUP: dict[str, int] = {}
_DEVA_TO_GROUP: dict[str, int] = {}
for _idx, (_romans, _devas) in enumerate(_EQUIVALENCE_GROUPS):
    for _r in _romans:
        _ROMAN_TO_GROUP[_r.lower()] = _idx
    for _d in _devas:
        _DEVA_TO_GROUP[unicodedata.normalize("NFC", _d)] = _idx

# Devanagari transliteration tables
_INDEP_VOWELS: dict[str, tuple[str, str]] = {
    "अ": ("a", "a"),
    "आ": ("aa", "a"),
    "इ": ("i", "i"),
    "ई": ("ee", "i"),
    "उ": ("u", "u"),
    "ऊ": ("oo", "u"),
    "ऋ": ("ri", "ri"),
    "ए": ("e", "e"),
    "ऐ": ("ai", "ai"),
    "ओ": ("o", "o"),
    "औ": ("au", "au"),
    "ऑ": ("o", "o"),
    "ॲ": ("e", "e"),
}

_CONSONANTS: dict[str, str] = {
    "क": "k",
    "क़": "q",
    "ख": "kh",
    "ख़": "kh",
    "ग": "g",
    "ग़": "gh",
    "घ": "gh",
    "ङ": "ng",
    "च": "ch",
    "छ": "chh",
    "ज": "j",
    "ज़": "z",
    "झ": "jh",
    "ञ": "ny",
    "ट": "t",
    "ठ": "th",
    "ड": "d",
    "ड़": "r",
    "ढ": "dh",
    "ढ़": "rh",
    "ण": "n",
    "त": "t",
    "थ": "th",
    "द": "d",
    "ध": "dh",
    "न": "n",
    "ऩ": "n",
    "प": "p",
    "फ": "ph",
    "फ़": "f",
    "ब": "b",
    "भ": "bh",
    "म": "m",
    "य": "y",
    "र": "r",
    "ऱ": "r",
    "ल": "l",
    "ळ": "l",
    "व": "v",
    "श": "sh",
    "ष": "sh",
    "स": "s",
    "ह": "h",
    # Precomposed nukta codepoints
    "\u0958": "q",
    "\u0959": "kh",
    "\u095a": "gh",
    "\u095b": "z",
    "\u095c": "r",
    "\u095d": "rh",
    "\u095e": "f",
    "\u095f": "y",
}

_MATRAS: dict[str, tuple[str, str]] = {
    "ा": ("aa", "a"),
    "ि": ("i", "i"),
    "ी": ("ee", "i"),
    "ु": ("u", "u"),
    "ू": ("oo", "u"),
    "ृ": ("ri", "ri"),
    "े": ("e", "e"),
    "ै": ("ai", "ai"),
    "ो": ("o", "o"),
    "ौ": ("au", "au"),
    "ॉ": ("o", "o"),
    "ॅ": ("e", "e"),
}

_VIRAMA = "\u094d"
_NUKTA = "\u093c"
_NASALS = {"\u0901", "\u0902"}  # chandrabindu, anusvara
_VISARGA = "\u0903"

# Affect classification lexicons
_SKIP_PHRASES: tuple[str, ...] = (
    "baat nahi karni",
    "baat nahin karni",
    "baat nhi karni",
    "baat nahi karna",
    "baat mat karo",
    "nahi batana",
    "nahin batana",
    "nhi batana",
    "nahi bolna",
    "nahin bolna",
    "mat pucho",
    "mat poochho",
    "mat puchho",
    "rehne do",
    "rahne do",
    "aage badho",
    "skip karo",
    "skip this",
    "skip please",
    "don t want to talk",
    "do not want to talk",
    "dont want to talk",
    "prefer not to talk",
    "rather not talk",
    "not comfortable talking",
    "leave this topic",
    "change the topic",
    "change the subject",
    "skip that",
    "move on",
    "not ready to talk",
    "rather not say",
    "prefer not to say",
    "don t ask",
    "do not ask",
    "dont ask",
    "बात नहीं करनी",
    "बात नहीं करना",
    "बात मत करो",
    "नहीं बताना",
    "नहीं बोलना",
    "मत पूछो",
    "मत पूछिए",
    "रहने दो",
    "रहने दीजिए",
    "आगे बढ़ो",
    "आगे बढ़िए",
    "छोड़ दीजिए",
)

_SKIP_TOKENS: frozenset[str] = frozenset(
    {"skip", "chhodo", "chodo", "छोड़ो", "छोडो", "स्किप"}
)

_GRIEF_PHRASES: tuple[str, ...] = (
    "guzar gaya",
    "guzar gayi",
    "guzar gaye",
    "guzar gayin",
    "guzar gayee",
    "gujar gaya",
    "gujar gayi",
    "gujar gaye",
    "gujar gayin",
    "gujar gayee",
    "guzar jaane",
    "gujar jaane",
    "chale gaye",
    "chali gayi",
    "chali gayin",
    "chhod kar chale",
    "mar gaya",
    "mar gayi",
    "mar gaye",
    "mar gayin",
    "marne ke baad",
    "passed away",
    "no more",
    "kho diya",
    "kho di",
    "nahi rahe",
    "nahin rahe",
    "nahi rahi",
    "nahin rahi",
    "गुज़र गए",
    "गुज़र गई",
    "गुज़र गईं",
    "गुज़र जाने",
    "गुजर गए",
    "गुजर गई",
    "गुजर जाने",
    "चले गए",
    "चली गईं",
    "चली गई",
    "मर गए",
    "मर गई",
    "मर गया",
    "खो दिया",
    "खो दी",
    "नहीं रहे",
    "नहीं रहीं",
    "नहीं रही",
)

_GRIEF_TOKENS: frozenset[str] = frozenset(
    {
        "guzar",
        "gujar",
        "guzre",
        "guzri",
        "inteqal",
        "intekaal",
        "nidhan",
        "dehant",
        "swargwas",
        "mar",
        "marne",
        "maut",
        "mrityu",
        "dard",
        "hospital",
        "aspatal",
        "icu",
        "funeral",
        "antim",
        "janaza",
        "rona",
        "roya",
        "royi",
        "roye",
        "rote",
        "royin",
        "ro",
        "rula",
        "aansu",
        "ansoo",
        "dukh",
        "dukhi",
        "gham",
        "gam",
        "shok",
        "afsos",
        "akela",
        "akelapan",
        "tadap",
        "beemar",
        "bimari",
        "died",
        "death",
        "grief",
        "grieving",
        "grieved",
        "mourning",
        "mourn",
        "mourned",
        "crying",
        "cried",
        "tears",
        "bereavement",
        "bereaved",
        "sorrow",
        "heartbreak",
        "heartbroken",
        "weep",
        "wept",
        "weeping",
        "khoya",
        "गुज़र",
        "गुजर",
        "गुज़रे",
        "गुज़री",
        "निधन",
        "देहांत",
        "स्वर्गवास",
        "इंतकाल",
        "मौत",
        "मृत्यु",
        "दर्द",
        "अस्पताल",
        "रो",
        "रोना",
        "रोया",
        "रोई",
        "रोए",
        "रोये",
        "रोते",
        "रोती",
        "रोता",
        "रोने",
        "आँसू",
        "आंसू",
        "दुख",
        "दुःख",
        "दुखी",
        "ग़म",
        "शोक",
        "अफ़सोस",
        "अफसोस",
        "अकेला",
        "अकेलापन",
        "बीमार",
        "बीमारी",
    }
)

_STRUGGLE_PHRASES: tuple[str, ...] = (
    "naukri chhut gayi",
    "naukri chhuti",
    "naukri chhoot gayi",
    "naukri gayi",
    "kaam nahi tha",
    "paise nahi the",
    "laid off",
    "नौकरी छूट गई",
    "नौकरी छूटी",
    "पैसे नहीं थे",
)

_STRUGGLE_TOKENS: frozenset[str] = frozenset(
    {
        "struggle",
        "struggled",
        "struggling",
        "struggles",
        "mushkil",
        "mushkilein",
        "mushkilon",
        "ladai",
        "jhagda",
        "garibi",
        "ghareebi",
        "pareshani",
        "pareshan",
        "dikkat",
        "dikkatein",
        "haar",
        "haare",
        "karz",
        "karza",
        "sangharsh",
        "tanaav",
        "chinta",
        "takleef",
        "berozgar",
        "berozgari",
        "majboori",
        "crisis",
        "failed",
        "failure",
        "fired",
        "rejected",
        "hardship",
        "hardships",
        "difficult",
        "difficulty",
        "poverty",
        "debt",
        "unemployed",
        "stress",
        "anxiety",
        "anxious",
        "painful",
        "worried",
        "conflict",
        "tough",
        "mehnat",
        "संघर्ष",
        "मुश्किल",
        "मुश्किलें",
        "लड़ाई",
        "झगड़ा",
        "गरीबी",
        "परेशानी",
        "परेशान",
        "दिक्कत",
        "तकलीफ़",
        "तकलीफ",
        "तनाव",
        "चिंता",
        "कर्ज़",
        "कर्ज",
        "मजबूरी",
        "बेरोज़गारी",
        "बेरोजगारी",
        "हार",
        "मेहनत",
    }
)

_PRIDE_PHRASES: tuple[str, ...] = (
    "pehli naukri",
    "first job",
    "first salary",
    "pehli kamai",
    "bought house",
    "ghar banaya",
    "पहली नौकरी",
    "पहली कमाई",
    "घर बनाया",
)

_PRIDE_TOKENS: frozenset[str] = frozenset(
    {
        "garv",
        "proud",
        "pride",
        "award",
        "medal",
        "trophy",
        "jeet",
        "jeeta",
        "jeeti",
        "safal",
        "safalta",
        "kaamyab",
        "kamyab",
        "kaamyabi",
        "kamyabi",
        "graduation",
        "graduated",
        "degree",
        "promotion",
        "promoted",
        "selected",
        "topper",
        "achievement",
        "achieved",
        "shadi",
        "shaadi",
        "wedding",
        "inauguration",
        "founded",
        "accomplished",
        "accomplishment",
        "success",
        "successful",
        "honored",
        "honor",
        "honour",
        "scholarship",
        "celebrated",
        "milestone",
        "गर्व",
        "इनाम",
        "मेडल",
        "जीत",
        "जीता",
        "जीती",
        "सफल",
        "सफलता",
        "कामयाब",
        "कामयाबी",
        "शादी",
        "उपलब्धि",
        "प्रमोशन",
    }
)

_NOSTALGIA_PHRASES: tuple[str, ...] = (
    "purane din",
    "wo din",
    "garmiyon ki chhutti",
    "good old days",
    "growing up",
    "childhood memories",
    "पुराने दिन",
    "वो दिन",
    "गर्मियों की छुट्टी",
)

_NOSTALGIA_TOKENS: frozenset[str] = frozenset(
    {
        "bachpan",
        "nani",
        "dadi",
        "dada",
        "nana",
        "aangan",
        "angan",
        "aam",
        "khel",
        "khelte",
        "khela",
        "garmiyon",
        "garmi",
        "chhutti",
        "chhuttiyan",
        "gaon",
        "gaav",
        "mohalla",
        "school",
        "dost",
        "yaari",
        "maa",
        "ma",
        "papa",
        "pitaji",
        "ammi",
        "abbu",
        "ghar",
        "khushbu",
        "khushboo",
        "barish",
        "baarish",
        "chai",
        "tyohar",
        "diwali",
        "holi",
        "eid",
        "lohri",
        "mithai",
        "laddu",
        "kheer",
        "kahani",
        "kahaniyan",
        "kisse",
        "lori",
        "jhoola",
        "bagicha",
        "mehak",
        "hansi",
        "muskaan",
        "pyar",
        "pyaar",
        "mohabbat",
        "khushi",
        "yaad",
        "yaadein",
        "grandmother",
        "grandfather",
        "grandma",
        "grandpa",
        "childhood",
        "mother",
        "father",
        "home",
        "garden",
        "courtyard",
        "mango",
        "mangoes",
        "summers",
        "summer",
        "monsoon",
        "stories",
        "laughter",
        "warmth",
        "fond",
        "fondly",
        "remember",
        "memories",
        "memory",
        "festival",
        "festivals",
        "sweets",
        "miss",
        "missed",
        "missing",
        "बचपन",
        "नानी",
        "दादी",
        "दादा",
        "नाना",
        "आँगन",
        "आंगन",
        "आम",
        "खेल",
        "खेलते",
        "गर्मियों",
        "छुट्टी",
        "गाँव",
        "गांव",
        "मोहल्ला",
        "स्कूल",
        "दोस्त",
        "माँ",
        "मां",
        "पापा",
        "पिताजी",
        "घर",
        "खुशबू",
        "ख़ुशबू",
        "बारिश",
        "चाय",
        "त्योहार",
        "दिवाली",
        "होली",
        "ईद",
        "मिठाई",
        "कहानी",
        "कहानियाँ",
        "कहानियां",
        "हँसी",
        "हंसी",
        "प्यार",
        "खुशी",
        "याद",
        "यादें",
    }
)

_YAAD_TOKENS: frozenset[str] = frozenset(
    {"yaad", "yaadein", "याद", "यादें", "miss", "missed", "missing"}
)

# Homograph-safe comparative lexicons for resolve_adaptive_language:
# Explicitly EXCLUDES English homographs (main, the, to, in, mere, par, are, do, yes,
# a, an, is, it, he, she, we, me, no) and shared cultural/place nouns (nani, dadi,
# lucknow, delhi, diwali, chai, school, college, hospital) from standalone Hinglish markers.
_STRONG_HINGLISH_MARKERS: frozenset[str] = frozenset(
    {
        "baare",
        "tarah",
        "saal",
        "waqt",
        "samay",
        "daur",
        "ghar",
        "mein",
        "hai",
        "hain",
        "tha",
        "thi",
        "hoon",
        "hun",
        "kya",
        "nahi",
        "nahin",
        "nhi",
        "bahut",
        "bohot",
        "aap",
        "aapka",
        "aapki",
        "aapke",
        "aapne",
        "hum",
        "humne",
        "hamara",
        "hamari",
        "hamare",
        "mera",
        "meri",
        "maine",
        "apna",
        "apne",
        "apni",
        "yaad",
        "yaadein",
        "bachpan",
        "zindagi",
        "jindagi",
        "jeevan",
        "kuch",
        "lekin",
        "aur",
        "jab",
        "tab",
        "kaisa",
        "kaisi",
        "kaise",
        "batao",
        "batayein",
        "bataiye",
        "batana",
        "rehta",
        "rehti",
        "rehte",
        "rahta",
        "rahti",
        "rahte",
        "gaya",
        "gayi",
        "gaye",
        "karna",
        "karni",
        "karte",
        "karta",
        "karti",
        "karo",
        "kariye",
        "kijiye",
        "kiya",
        "kiye",
        "chhodo",
        "chodo",
        "sunao",
        "sunaiye",
        "suno",
        "suniye",
        "rehne",
        "rahne",
        "badho",
        "aage",
        "peeche",
        "pehle",
        "baad",
        "pehla",
        "pehli",
        "dusra",
        "dusri",
        "sab",
        "sabhi",
        "woh",
        "yeh",
        "yah",
        "yahan",
        "wahan",
        "kahan",
        "kab",
        "kaun",
        "kyon",
        "kyunki",
        "kyuki",
        "agar",
        "magar",
        "phir",
        "abhi",
        "tabhi",
        "hamesha",
        "kabhi",
        "subah",
        "shaam",
        "raat",
        "khushi",
        "dukh",
        "dard",
        "pyar",
        "pyaar",
        "dost",
        "yaari",
        "kahani",
        "kahaani",
        "kahaniyan",
        "kisse",
        "kissa",
        "baat",
        "baatein",
        "gaon",
        "gaav",
        "aangan",
        "mohalla",
        "gali",
        "bagicha",
        "khushbu",
        "khushboo",
        "barish",
        "baarish",
        "garmi",
        "garmiyon",
        "sardi",
        "mithai",
        "khana",
        "chhutti",
        "chhuttiyan",
        "shadi",
        "shaadi",
        "naukri",
        "kaam",
        "mehnat",
        "sangharsh",
        "safalta",
        "garv",
        "mushkil",
        "pareshani",
        "guzar",
        "gujar",
        "roye",
        "rona",
        "roya",
        "royi",
        "aansu",
        "sapne",
        "sapna",
        "safar",
        "ehsaas",
        "sneh",
        "namaste",
        "ji",
        "haan",
        "bilkul",
        "zaroor",
        "shayad",
        "achha",
        "accha",
        "achhi",
        "acche",
        "bada",
        "badi",
        "bade",
        "chhota",
        "chhoti",
        "chhote",
        "pyaari",
        "pyara",
        "pyare",
        "shuru",
        "shuruat",
        "purane",
        "purani",
        "naya",
        "nayi",
        "naye",
        "zyada",
        "jyada",
        "thoda",
        "thodi",
        "lagta",
        "lagti",
        "lagte",
        "laga",
        "lagi",
        "lage",
        "milta",
        "milti",
        "milte",
        "mila",
        "mili",
        "mile",
        "dekha",
        "dekhi",
        "dekhe",
        "samajh",
        "samjha",
        "samjhi",
        "socha",
        "sochi",
        "pata",
        "bina",
        "liye",
        "wala",
        "wali",
        "wale",
        "jaise",
        "waise",
        "taaki",
        "chaliye",
        "aaiye",
        "chale",
        "chali",
        "aaya",
        "aayi",
        "aaye",
        "diya",
        "liya",
        "unke",
        "unki",
        "unka",
        "unhone",
        "iska",
        "iski",
        "iske",
        "uska",
        "uski",
        "uske",
        "mujhe",
        "humein",
        "hume",
        "tum",
        "tumhara",
        "tumhari",
        "ka",
        "ke",
        "ki",
        "ko",
        "ne",
        "se",
        "hua",
        "hui",
        "hue",
        "khate",
        "khata",
        "khati",
        "bolna",
        "pucho",
        "poochho",
        "puchho",
        "bhul",
        "bhool",
        "sukoon",
        "sahaj",
        "saath",
        "paas",
        "khaas",
        "naam",
        "aam",
    }
)

_HINDI_SYNTAX_MARKERS_FOR_MAIN: frozenset[str] = frozenset(
    {
        "mein",
        "ne",
        "ko",
        "se",
        "par",
        "tha",
        "thi",
        "hoon",
        "hun",
        "rehta",
        "rehti",
        "rehte",
        "gaya",
        "gayi",
        "gaye",
        "karta",
        "karti",
        "karte",
        "hai",
        "hain",
        "nahi",
        "nahin",
        "mera",
        "meri",
        "apne",
        "apni",
    }
)

# Excludes "yes" and "in" (as well as "the", "to", "a", "an", "it", "he", "she", "we", "me", "no", "do")
# so short ambiguous inputs like "Yes, 1998 in Delhi" score 0 and safely fall back to requested.
_STRONG_ENGLISH_MARKERS: frozenset[str] = frozenset(
    {
        "was",
        "were",
        "is",
        "are",
        "have",
        "had",
        "has",
        "did",
        "didn",
        "would",
        "could",
        "should",
        "wasn",
        "weren",
        "wouldn",
        "couldn",
        "shouldn",
        "doesn",
        "don",
        "hasn",
        "haven",
        "hadn",
        "lived",
        "remember",
        "because",
        "childhood",
        "mother",
        "father",
        "grandmother",
        "grandfather",
        "family",
        "when",
        "while",
        "during",
        "every",
        "always",
        "often",
        "used",
        "growing",
        "about",
        "around",
        "through",
        "though",
        "before",
        "after",
        "morning",
        "evening",
        "house",
        "garden",
        "my",
        "our",
        "their",
        "his",
        "her",
        "they",
        "there",
        "where",
        "which",
        "with",
        "from",
        "this",
        "that",
        "you",
        "your",
        "home",
        "years",
        "year",
        "story",
        "stories",
        "memories",
        "memory",
        "grew",
        "went",
        "came",
        "felt",
        "loved",
        "missed",
        "missing",
        "mourning",
        "bereaved",
        "struggled",
        "proud",
        "worked",
        "tell",
        "please",
        "thank",
        "thanks",
        "today",
        "yesterday",
        "together",
        "someone",
        "something",
        "everything",
        "nothing",
    }
)


def _transliterate_devanagari_token(word: str) -> tuple[str, ...]:
    """Algorithmically transliterate an NFC Devanagari word to Hinglish forms."""
    nfc_word = unicodedata.normalize("NFC", word)
    # Parse into units: ('C', base_roman, vowel_pair | None, has_virama, nasal) or ('V', pair, nasal)
    units: list[dict[str, Any]] = []
    i = 0
    n = len(nfc_word)
    while i < n:
        ch = nfc_word[i]
        # Combine base + nukta if separated (e.g. ख + \u093c)
        if i + 1 < n and nfc_word[i + 1] == _NUKTA and (ch + _NUKTA) in _CONSONANTS:
            ch = ch + _NUKTA
            i += 2
        else:
            i += 1

        if ch in _CONSONANTS:
            base = _CONSONANTS[ch]
            vowel_pair: tuple[str, str] | None = None
            has_virama = False
            nasal = ""
            if i < n and nfc_word[i] == _VIRAMA:
                has_virama = True
                i += 1
            elif i < n and nfc_word[i] in _MATRAS:
                vowel_pair = _MATRAS[nfc_word[i]]
                i += 1
            while i < n and (nfc_word[i] in _NASALS or nfc_word[i] == _VISARGA):
                if nfc_word[i] in _NASALS:
                    nasal = "n"
                elif nfc_word[i] == _VISARGA:
                    nasal = "h"
                i += 1
            units.append(
                {
                    "kind": "C",
                    "base": base,
                    "vowel": vowel_pair,
                    "virama": has_virama,
                    "nasal": nasal,
                }
            )
        elif ch in _INDEP_VOWELS:
            v_pair = _INDEP_VOWELS[ch]
            nasal = ""
            while i < n and (nfc_word[i] in _NASALS or nfc_word[i] == _VISARGA):
                if nfc_word[i] in _NASALS:
                    nasal = "n"
                elif nfc_word[i] == _VISARGA:
                    nasal = "h"
                i += 1
            units.append({"kind": "V", "vowel": v_pair, "nasal": nasal})
        else:
            # Skip stray Devanagari digits/punctuation
            continue

    if not units:
        return ()

    # Determine inherent schwa retention for bare consonants (kind=='C', vowel is None, virama is False)
    total = len(units)
    # Track which units have an explicit vowel (independent vowel or matra)
    has_explicit_vowel = [
        (u["kind"] == "V") or (u["kind"] == "C" and u["vowel"] is not None) for u in units
    ]
    keep_schwa = [False] * total

    # Evaluate right-to-left for accurate Hindi schwa deletion
    for idx in range(total - 1, -1, -1):
        u = units[idx]
        if u["kind"] != "C" or u["vowel"] is not None or u["virama"]:
            continue
        if idx == 0:
            keep_schwa[idx] = True
        elif idx == total - 1:
            # Keep final 'a' only after a virama conjunct (e.g. मित्र -> mitra)
            prev_u = units[idx - 1]
            keep_schwa[idx] = prev_u["kind"] == "C" and prev_u["virama"]
        else:
            prev_u = units[idx - 1]
            next_u = units[idx + 1]
            if prev_u["kind"] == "C" and prev_u["virama"]:
                keep_schwa[idx] = True
            elif u["nasal"]:
                keep_schwa[idx] = True
            elif next_u["kind"] == "V":
                # Before independent vowel (e.g. लखनऊ -> न + ऊ -> 'na' + 'u')
                keep_schwa[idx] = True
            elif next_u["kind"] == "C":
                next_sounds_vowel = has_explicit_vowel[idx + 1] or keep_schwa[idx + 1]
                # Drop medial schwa when preceded by a vowel-bearing unit and followed by one
                prev_sounds_vowel = has_explicit_vowel[idx - 1] or keep_schwa[idx - 1]
                if prev_sounds_vowel and next_sounds_vowel and not next_u["virama"]:
                    keep_schwa[idx] = False
                else:
                    keep_schwa[idx] = True

    long_chars: list[str] = []
    short_chars: list[str] = []
    for idx, u in enumerate(units):
        nasal = u["nasal"]
        if nasal == "n" and idx + 1 < total and units[idx + 1]["kind"] == "C":
            next_base = units[idx + 1]["base"]
            if next_base in ("p", "ph", "f", "b", "bh", "m"):
                nasal = "m"

        if u["kind"] == "V":
            long_v, short_v = u["vowel"]
            long_chars.append(long_v + nasal)
            short_chars.append(short_v + nasal)
        else:
            long_chars.append(u["base"])
            short_chars.append(u["base"])
            if u["vowel"] is not None:
                long_v, short_v = u["vowel"]
                long_chars.append(long_v)
                short_chars.append(short_v)
            elif keep_schwa[idx]:
                long_chars.append("a")
                short_chars.append("a")
            if nasal:
                long_chars.append(nasal)
                short_chars.append(nasal)

    primary = "".join(long_chars).strip()
    secondary = "".join(short_chars).strip()
    results = [tok for tok in (primary, secondary) if tok]
    # Deduplicate preserving order
    seen: list[str] = []
    for tok in results:
        if tok not in seen:
            seen.append(tok)
    return tuple(seen)


class LanguageService:
    """Provides NFC normalization, script detection, phonetic aliases, and affect tagging."""

    def normalize_nfc(self, text: str) -> str:
        return unicodedata.normalize("NFC", text)

    def detect_script_mode(self, text: str, requested: LanguageMode = "auto") -> str:
        normalized = self.normalize_nfc(text)
        req = (requested or "auto").strip().lower()
        if not normalized.strip():
            if req == "hindi":
                return "hindi"
            if req == "english":
                return "english"
            return "hinglish"

        has_devanagari = bool(_DEVANAGARI_WORD_RE.search(normalized))
        has_latin = bool(_LATIN_LETTER_RE.search(normalized))

        if has_devanagari and has_latin:
            return "mixed"
        if req in ("hindi", "hinglish"):
            return req
        if has_devanagari:
            return "hindi"
        if req == "english":
            return "english"
        return "hinglish"

    def resolve_adaptive_language(
        self, text: str, requested: LanguageMode = "hinglish"
    ) -> Literal["hindi", "hinglish", "english", "mixed"]:
        normalized = self.normalize_nfc(text)
        req = (requested or "hinglish").strip().lower()
        if not normalized.strip():
            if req == "hindi":
                return "hindi"
            if req == "english":
                return "english"
            return "hinglish"

        has_devanagari = bool(_DEVANAGARI_WORD_RE.search(normalized))
        has_latin = bool(_LATIN_LETTER_RE.search(normalized))

        if has_devanagari and has_latin:
            return "mixed"
        if has_devanagari:
            return "hindi"

        latin_tokens = [tok.casefold() for tok in _LATIN_ALPHA_RE.findall(normalized)]
        token_set = set(latin_tokens)
        hg_score = sum(1 for tok in latin_tokens if tok in _STRONG_HINGLISH_MARKERS)
        if "main" in token_set and (token_set & _HINDI_SYNTAX_MARKERS_FOR_MAIN):
            hg_score += sum(1 for tok in latin_tokens if tok == "main")
        en_score = sum(1 for tok in latin_tokens if tok in _STRONG_ENGLISH_MARKERS)

        if hg_score >= 1 and hg_score >= en_score:
            return "hinglish"
        if en_score >= 2 and hg_score == 0:
            return "english"
        if en_score >= 1 and hg_score == 0 and req == "english":
            return "english"

        if req == "hindi":
            return "hindi"
        if req == "english":
            return "english"
        return "hinglish"

    def classify_affect(self, text: str) -> AffectTag:
        normalized = self.normalize_nfc(text)
        if not normalized.strip():
            return "neutral_detail"

        tokens = [
            tok.casefold() if _LATIN_WORD_RE.fullmatch(tok) else tok
            for tok in _TOKEN_SCAN_RE.findall(normalized)
        ]
        token_set = set(tokens)
        padded_tokens = f" {' '.join(tokens)} "

        # 1. Explicit skip / topic deferral takes highest precedence
        if any(f" {phrase} " in padded_tokens for phrase in _SKIP_PHRASES):
            return "hesitant_skip"
        if token_set & _SKIP_TOKENS:
            return "hesitant_skip"

        # 2. Score affective dimensions carefully using exact tokens + token-bounded phrases
        grief_score = 0
        for phrase in _GRIEF_PHRASES:
            if f" {phrase} " in padded_tokens:
                grief_score += 4
        grief_hits = token_set & _GRIEF_TOKENS
        grief_score += 3 * len(grief_hits)

        struggle_score = 0
        for phrase in _STRUGGLE_PHRASES:
            if f" {phrase} " in padded_tokens:
                struggle_score += 3
        struggle_score += 2 * len(token_set & _STRUGGLE_TOKENS)

        pride_score = 0
        for phrase in _PRIDE_PHRASES:
            if f" {phrase} " in padded_tokens:
                pride_score += 3
        pride_score += 2 * len(token_set & _PRIDE_TOKENS)

        nostalgia_score = 0
        for phrase in _NOSTALGIA_PHRASES:
            if f" {phrase} " in padded_tokens:
                nostalgia_score += 3
        nostalgia_hits = token_set & _NOSTALGIA_TOKENS
        nostalgia_score += 2 * len(nostalgia_hits)

        # 'yaad' / 'याद' reinforces grief when strong grief markers exist,
        # otherwise gently tilts toward warm nostalgia unless accompanied by loss cues.
        has_yaad = bool(token_set & _YAAD_TOKENS)
        if has_yaad and grief_score >= 3:
            grief_score += 2

        if grief_score >= 3 and grief_score >= struggle_score and grief_score >= pride_score:
            return "grief_loss"
        if struggle_score >= 2 and struggle_score > pride_score and struggle_score >= nostalgia_score:
            return "struggle_conflict"
        if pride_score >= 2 and pride_score >= nostalgia_score and pride_score >= struggle_score:
            return "pride_milestone"
        if nostalgia_score >= 2:
            return "nostalgia_warm"
        return "neutral_detail"

    def build_search_aliases(self, text: str) -> str:
        normalized = self.normalize_nfc(text)
        if not normalized.strip():
            return ""

        alias_tokens: set[str] = set()
        raw_tokens = _TOKEN_SCAN_RE.findall(normalized)

        for tok in raw_tokens:
            if _DEVANAGARI_WORD_RE.fullmatch(tok):
                nfc_tok = unicodedata.normalize("NFC", tok)
                alias_tokens.add(nfc_tok)
                group_idx = _DEVA_TO_GROUP.get(nfc_tok)
                if group_idx is not None:
                    romans, devas = _EQUIVALENCE_GROUPS[group_idx]
                    alias_tokens.update(romans)
                    for d in devas:
                        alias_tokens.add(unicodedata.normalize("NFC", d))
                else:
                    # Algorithmic transliteration fallback for unseen Devanagari words
                    for roman_form in _transliterate_devanagari_token(nfc_tok):
                        if roman_form:
                            alias_tokens.add(roman_form)
                            r_group = _ROMAN_TO_GROUP.get(roman_form)
                            if r_group is not None:
                                romans, devas = _EQUIVALENCE_GROUPS[r_group]
                                alias_tokens.update(romans)
                                for d in devas:
                                    alias_tokens.add(unicodedata.normalize("NFC", d))
            else:
                low_tok = tok.casefold()
                if len(low_tok) >= 2 or len(raw_tokens) == 1:
                    alias_tokens.add(low_tok)
                group_idx = _ROMAN_TO_GROUP.get(low_tok)
                if group_idx is not None:
                    romans, devas = _EQUIVALENCE_GROUPS[group_idx]
                    alias_tokens.update(romans)
                    for d in devas:
                        alias_tokens.add(unicodedata.normalize("NFC", d))

        return " ".join(sorted(alias_tokens))

    def build_tts_hints(
        self, text: str, script_mode: str, affect_tag: AffectTag
    ) -> dict[str, Any]:
        normalized = self.normalize_nfc(text)
        has_devanagari = bool(_DEVANAGARI_WORD_RE.search(normalized))
        mode = (script_mode or "hinglish").strip().lower()
        if mode in ("hindi", "mixed") or has_devanagari:
            lang = "hi-IN"
        elif mode == "english":
            lang = "en-US"
        else:
            lang = "en-IN"

        pacing: dict[AffectTag, tuple[float, float]] = {
            "grief_loss": (0.84, 0.92),
            "hesitant_skip": (0.90, 0.96),
            "struggle_conflict": (0.92, 0.95),
            "nostalgia_warm": (0.95, 1.00),
            "pride_milestone": (1.03, 1.04),
            "neutral_detail": (1.00, 1.00),
        }
        rate, pitch = pacing.get(affect_tag, (1.00, 1.00))
        return {
            "lang": lang,
            "rate": rate,
            "pitch": pitch,
            "tone": affect_tag,
        }
