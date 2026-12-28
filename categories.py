"""Sorts competitions into categories from the words in their titles."""
from __future__ import annotations

import re

VERSION = 5  # raise this when the rules change, and saved competitions are sorted again
VEHICLE = re.compile(
    r"\b(audi|bmw|mercedes|merc|amg|porsche|ferrari|lamborghini|mclaren (?!cap|lanyard|tee|hat)|bentley|aston martin|jaguar|land ?rover|range ?rover|"
    r"defender|vw|volkswagen|golf (?:r\b|gti|mk)|tiguan|transporter|ford (?!.{0,20}(?:cap|tee))|fiesta|focus (?:rs|st)|mustang|ranger|raptor|transit|toyota|"
    r"yaris|supra|nissan|gt-?r|qashqai|honda|civic|mazda|mx-5|subaru|impreza|volvo|xc90|mini (?:cooper|countryman|jcw|sprite)|mitsubishi|lancer|"
    r"countryman|renault|megane|clio|peugeot|vauxhall|corsa|seat (?:leon|ibiza)|cupra|skoda|kia|hyundai|tesla|lexus|abarth|fiat|alfa romeo|"
    r"cars?(?! (?:detail|clean|wash|care|seat|kit|mat|wax|vac|park|transporter|drift))|supercar|\d+ ?bhp|hot hatch)\b", re.I)

# Checked from the top; the first match wins, so the more particular rules come first.
RULES: list[tuple[str, re.Pattern[str]]] = [(name, re.compile(rx, re.I)) for name, rx in (
    ("Site credit & tickets",
     r"site credit|website credit|\bcredit (?:comp|crunch)|ticket booster|(?:odds|boost your) (?:booster|odds)|\btickets? (?:worth|bundle|giveaway)|"
     r"\d+,? ?x? ?tickets?,? (?:to|for|into|worth)|\bannual membership|\bentries into\b|dream points|"
     r"\bwin .{0,30}\btickets\b(?!.{0,20}(?:concert|festival|match|gp|grand prix|hyde park))"),
    ("Pokémon & TCG",
     r"pok[eé\- ]?mon|\bpok[eé]?\b|pok[eé]dex|\bpok[- ]mon|charizard|pikachu|garchomp|gengar|elite trainer|\betb\b|\btcg\b|yu-?gi-?oh|one piece\b|lorcana|"
     r"magic the gathering|\bmtg\b|crown zenith|ascended heroes|prismatic evolutions|destined rivals|surging sparks|paldean? fates|perfect order|mega evolution|team rocket|mewtwo|eevee|collector (?:pack|booster)|booster (?:box|bundle|pack)|pack (?:rip|chase)|packs packs"),
    ("Sports cards",
     r"\btopps\b|\bpanini\b|hobby box|patch auto|match worn|trading card|graded card|\bpsa ?\d|slab\b|eccellenza|super ?fractor|case break"),
    ("Beauty & fragrance",
     r"parfum|perfume|aftershave|tom ford|\bed[pt]\b|\beau d|margiela|fragrance|\bcreed\b|baccarat rouge|ombre nomad|\bdrunk elephant|beauty|skincare|make-?up|\brituals\b|cryoglow|\bled (?:face|mask)|"
     r"flexstyle|airwrap|hair (?:styler|dryer|straighten)|silki|\bghd\b|\blanc[oô]me|\bairstrait"),
    ("Sport & memorabilia", r"\b(?:cap|tee|t-?shirt|polo|lanyard|mini helmet|crew sweat|bodywork)\W*$|\b(?:signed|match worn) .{0,20}shirt"),
    ("Watches",
     r"\brolex|\bomega\b|\btudor\b|tag heuer|breitling|\bcartier|audemars|patek|hublot|\bseiko|\btissot|\bpanerai|\bbulova|\bbamford|"
     r"datejust|submariner|daytona|gmt[- ]master|sky-?dweller|yacht-?master|speedmaster|moonswatch|chronograph|new wrist|"
     r"\bwatch(?:es)?\b(?<!apple watch)(?<!galaxy watch)(?<!garmin watch)(?<!smart watch)"),
    ("Houses",
     r"dream home|brand[- ]new home|\bhouse\b(?! (?:clean|plant|of))|(?<!aston )\bvilla\b|\bcottage\b|\bbungalow\b|\bapartment\b|\b\d[- ]?bed(?:room)?\b|"
     r"lake ?side|holiday home|home worth|town ?house"),
    ("LEGO", r"\blego\b|\btechnic\b|at-at|diagon alley|hogsmeade|mos eisley|\bbrick set|building set|retired .{0,20}\bset\b|(?:batman|star wars|harry potter) set"),
    ("Toys & collectables",
     r"1:\d+ scale|\bplaymobil|hot wheels|\barrma\b|\bhornby|model railway|traxxas|\brc\b.{0,12}(?:car|truck|set)|warhammer|funko|tamiya|jellycat|scalextric|smyths|"
     r"figure (?:set|box)|\btrampoline|mini fridge|go-?kart|drift rider|\bretro collection"),
    ("Guitars & music",
     r"guitar|\bfender\b|\bgibson\b|epiphone|\bprs\b|\bibanez|rickenbacker|\btakamine|\btelecaster|stratocaster|les paul|\bmartin 0|\bovation\b|"
     r"\bchapman\b|stingray|\bamp\b|\bamplifier|modelling amp|\bpedal ?board|\bdj (?:deck|controller|set)|\bpiano|\bdrum kit|\bvinyl|\bddj|alphatheta"),
    ("Whisky, wine & beer",
     r"whisk(?:e?y|ies)|\bmacallan|\bardbeg|\bdalmore|kilchoman|\bbushmills|\btamdhu|\bhakushu|yoichi|single malt|\bcognac|\bbrandy\b|\brum\b|\bgin\b|"
     r"\bvodka|\btequila|champagne|\bwine\b|prosecco|\bbeer|guinness|perfectdraft|\barran\b|drinks hamper|\bstar hill farm"),
    ("Vans & campers",
     r"\bvans?\b(?! (?:gogh|den?|der|dash|dijk|damme|persie|halen|old skool|trainers))|campervan|\bcamper\b|motorhome|roller team|\bcaravan|\btransit\b|transporter\b|\bsprinter\b|\bvivaro|\bscania|\blorry|\btruck\b(?!.{0,12}\brc)|"
     r"horsebox|\btrailer\b"),
    ("Motorbikes & e-bikes",
     r"motor ?bike|motorcycle|\bducati|\baprilia|kawasaki|\byamaha (?!guitar)|\bktm\b|\btriumph\b|harley|vtr1000|\bcbr|sx-?125|sur-?ron|talaria|quad bike|"
     r"\brg500|\bsuzuki|\bmoped|\bscooter\b|e-?bike|electric (?:mountain )?bi(?:ke|cycle)?\b|dirt bike|\bcbx|\bvfr\d|\bxr\d{3}|\bz50|\bcrf\d|fireblade|goldwing|\byz\d|\btrx\b|\bmountain bi|\bbicycle|stereo hybrid|\bshoei|open face helmet|\bcardo\b|"
     r"\bkriega|jet ?ski|\bpit ?bike|\bstark varg"),
    ("Farm & fuel",
     r"tractor|john deere|massey ferguson|cattle|\blamb\b|\bhoggets|\bsheep\b|\bheating oil|home heating|litres of|wood pellets|\bkiln|\blogs\b|briquette|"
     r"red diesel|(?:fuel|petrol) (?:voucher|card)|deerhunter|digger|\bfarm\b"),
    ("Cars", VEHICLE.pattern),
    ("Fishing",
     r"\bcarp(?:y|ing|ers?|mas)?\b|\bbivvy|\bkorda\b|\btrakker\b|\bridgemonkey|\bdelkim|\bnash (?:titan|mf|trax)|\bboilies?\b|\bfeeder rod|\bbait\b|"
     r"\bbaits\b|\breels?\b(?! ?in)|\brods?\b|\btackle\b|fishing|\bfox (?:eos|edges|halo|camolite|bivvy|frontier)|incredible fox|\bkeepnets?|\bpole\b|\bpoles\b|"
     r"\bpreston (?!north)|\bguru\b|\bdaiwa|\bshimano|\bmatrix (?:3d|mini|ethos|xtr)|\bsonubaits|\bdrennan|\bmainline\b|\bsticky krill|\bavid\b|"
     r"\bgroundbait|\bunhooking|\bbrolly|landing nets?|bite alarm|\bangler|kaizen|\bseatrek|\bpenn slammer|\bfolding drop net|on the peg|hook me|"
     r"\bfish (?:for|of)|cc moore|savage gear|ollyskins|tronix|\bspod\b|\bmaggots?\b|fortis bays|milky maple|\d+ ?kg .{0,30}\d+ ?mm|\bmap tks|reel in|big fish"),
    ("Golf",
     r"(?<!mk1 )(?<!mk2 )(?<!mk4 )\bgolf\b(?! (?:r\b|gti|mk))|titleist|taylormade|\bping g|callaway|scotty cameron|\bputter|\bvokey|(?<!samsung )\bodyssey\b(?! (?:g\d|oled))|powakaddy|motocaddy|"
     r"\birons\b|\bwedges?\b|new driver|mini driver|\bcaddy\W?s?\b|masters tickets|\bryder cup"),
    ("Gold, silver & jewellery",
     r"\bgold (?:bar|coin|sovereign|proof|minted|bullion|britannia|&)|\d+(?:g|oz|kg) (?:of )?(?:24ct |pure |fine )?(?:gold|silver)|\bsovereign\b|\bbullion|"
     r"silver (?:bar|coin|stash|britannia)|royal mint|gold (?:and|&) silver|touch of gold|gold baubles|diamond|\bnecklace|\bbracelet|\bearrings|"
     r"eternity (?:band|ring)|\bring!?$|jewell?ery|\bcarat\b|\bpandora"),
    ("Gaming & consoles",
     r"playstation|\bps ?5\b|\bxbox|nintendo|switch 2|\bswitch\b|steam (?:deck|gift)|rog ally|\bconsole|meta quest|gta ?(?:vi|6)|grand theft auto|\bzelda|"
     r"donkey kong|\barcade\b|racing sim|drift sim|\bsim rig|\bplaydate|retro games|\bgaming (?:chair|bundle|vault)|xr glasses|\bviture|gaming controller|8bitdo|gamesir"),
    ("Kitchen & coffee",
     r"\bninja\b|air ?fryer|coffee|espresso|\bsage\b|delonghi|de.longhi|nespresso|kitchen|\bcookware|le creuset|\bblender|knife block|pan set|\bfridge|"
     r"dinnerware|\bsmeg\b|kitchenaid|\bcreami|\bbarista"),
    ("PCs & laptops",
     r"\bpc\b|\brtx\b|\bryzen|gaming pc|laptop|macbook|\bimac\b|\bcpu\b|graphics card|\bmonitor\b|core ultra|\b\d{4}x3d|secretlab|\bssd\b|titan evo|magnus pro|odyssey (?:g\d|oled)|\brazer\b|gaming (?:keyboard|mouse|desk)"),
    ("Phones & tablets", r"iphone|\bipad|samsung galaxy|\bgalaxy (?:s|z|tab)|\bs2\d\b|\bpixel \d|samsung (?:or|bundle)|\btablet|\bkindle|ultimate apple bundle|apple bundle|\bsmartphone"),
    ("TV, audio & smart home",
     r"\boled\b|\bqled\b|\btv\b|soundbar|turntable|\bsonos|headphones?|airpods|air pods|\bspeaker|\becho\b|smart home|homeview|homepod|projector|audio combo|\bbose\b|"
     r"\bring doorbell|\bmarshall\b"),
    ("Gadgets & cameras",
     r"\bdji\b|drone|camera|\bgopro|garmin|smart ?watch|apple watch|\boura\b|\bwhoop\b|3d printer|bambu|power station|\bbluetti|\becoflow|\banker\b|"
     r"telescope|\btech\b|headlamp|\bpower pack|\bsnapmaker"),
    ("Designer & fashion",
     r"louis vuitton|\blv\b|\bprada\b|\bgucci|\bchanel|\bhermes|\bdior\b|\bbalenciaga|canada goose|\bmoncler|\brimowa|\bugg\b|\bhandbag|\bkeepall|\bjacket\b|"
     r"\bparka\b|\bhoodie|\btrainers?\b|\bjordans?\b|\byeezy|\bnike\b|running shoe|\bboots\b|clothing|workwear|dryrobe|sweatshirt|\boodie|designer|luxury goods|williams spring|\basos\b"),
    ("Home & cleaning",
     r"\blaundry|\bvacuum|\bhoover|\bshark\b|\bdyson|\bhenry\b|\bvax\b|\beufy|robot (?:vac|mop)|\bmop\b|cleaning|washer|dryer\b|washing machine|\bbed(?:frame|s)?\b|mattress|"
     r"\bsofa|furniture|\bhome makeover|\baquarium|\bcandle|\byankee|\bappliance"),
    ("Tools & DIY",
     r"milwaukee|dewalt|makita|\btools?\b|snap-?on|\bdrill|\bwera\b|knipex|\birwin\b|estwing|paslode|\bnailer|\bwelding|laser level|\bsocket kit|impactor|"
     r"diagnostic scanner|\bpliers|\bchisel|rafters? square|18v battery|\bfestool|\bstihl|chainsaw|generator|detailing|car care|\bimpact driver|jerry can"),
    ("Garden & outdoors",
     r"\bbbq|barbecue|\booni|\bcobb\b|hot ?tub|garden|\blawn|mower|\bstove\b|fire ?pit|\bpatio|pizza oven|\byeti\b|\bcooler\b|camping|\btent\b|\bkayak|\bpaddle ?board|walking bundle|big green egg"),
    ("Holidays & experiences",
     r"holiday|\btrip\b|cruise|disney|maldives|dubai|centre ?parcs|center parcs|\bspa day|(?:city|spring|winter|weekend|luxury|short) break|flights|getaway|\bhotel\b|\bresort\b|shopping spree|"
     r"\bibiza|\btenerife|\blapland|new york|las vegas(?! cap)|round the clock|race weekend"),
    ("Concerts, sport & events",
     r"festival|concert|grand prix|\bindy 500|grand national|hospitality|\b3arena|\bcroke park|\banfield|wembley|old trafford|\bgig\b|garth brooks|ella langley|"
     r"\bworld cup|gold circle|\w+ v \w+ (?:tickets|ticket)|\bsix nations?\b|\bcheltenham"),
    ("Sport & memorabilia",
     r"\bsigned\b|\bshirt\b|\bdarts?\b|dartboard|\bwinmau|\btarget omni|\bgym\b|\bpadel|pickleball|\bfootball|\bf1\b|formula 1|\bhelmet\b|\bcap!?$|lanyard|"
     r"hamilton|verstappen|norris|leclerc|piastri|\bhunt t7|red bull|\bjersey|\btee!?$|racing jacket|\bboxing gloves|\bpeloton|\bmessi\b|ronaldo|\bliverpool\b|"
     r"\barsenal\b|\bchelsea\b|\bman(?:chester)? u(?:td|nited)|\bleeds\b|\bbarcelona\b"),
    ("Vouchers & gift cards",
     r"voucher|gift ?cards?|\bargos\b|\bamazon\b|supermarket|\bfood shop|\btesco|\basda|\baldi\b|sainsbury|\buber eats|\bjust eat|christmas bills|\bjohn lewis"),
    ("Cash",
     r"^(?:win )?£\s?[\d,.]+\s?(?:k|m|million)?\b.{0,28}\b(?:cash|in your bank|bank transfer|for \d+p|for £|for 20\d\d|instantly|into their)|\bcash\b|tax[- ]free|\bcash builder|jackpot|"
     r"^(?:win |the |guaranteed .*)?£[\d,.]+k?\W*(?:$|[-–—|#*]|for\b|a month|in your|in instants?|x \d|\+)|^\W*(?:low odds)?\W*£[\d,.]+k?\s*(?:$|[-–])|"
     r"\d+ ?x ?£[\d,.]+k?(?:['’]?s\b|.{0,3} winners)|winners of £|\bgrand\b|\bin your bank|\bfivers?\b|\bpayday|pay packet|cashpot|much money|^£[\d,.]+k?\s+bb\b|£[\d,.]+k? for (?:£|\d+p)|into their bank|money (?:bags|tree)|£[\d,.]+ (?:each|main win|end prize)"),
)]

DISPLAY = [  # the order used in the app, with an icon for each
    ("Cash", "💷"), ("Cars", "🚗"), ("Vans & campers", "🚐"), ("Motorbikes & e-bikes", "🏍️"), ("Houses", "🏠"), ("Watches", "⌚"),
    ("Gold, silver & jewellery", "🥇"), ("Phones & tablets", "📱"), ("Gaming & consoles", "🎮"), ("PCs & laptops", "💻"),
    ("TV, audio & smart home", "📺"), ("Gadgets & cameras", "📷"), ("Pokémon & TCG", "⚡"), ("Sports cards", "🃏"), ("LEGO", "🧱"),
    ("Toys & collectables", "🧸"), ("Kitchen & coffee", "☕"), ("Home & cleaning", "🧹"), ("Beauty & fragrance", "💄"),
    ("Designer & fashion", "👜"), ("Tools & DIY", "🛠️"), ("Garden & outdoors", "🌳"), ("Farm & fuel", "🚜"), ("Fishing", "🎣"), ("Golf", "⛳"),
    ("Sport & memorabilia", "🏆"), ("Guitars & music", "🎸"), ("Whisky, wine & beer", "🥃"), ("Holidays & experiences", "✈️"),
    ("Concerts, sport & events", "🎟️"), ("Vouchers & gift cards", "🎁"), ("Instant-win games", "🎰"), ("Site credit & tickets", "🎫"), ("Other", "✨"),
]
CATEGORIES = [name for name, _ in DISPLAY]
ICONS = dict(DISPLAY)
RENAMED = {  # categories used by earlier versions, so a saved filter keeps its meaning
    "Tech & PCs": ["Phones & tablets", "Gaming & consoles", "PCs & laptops", "TV, audio & smart home", "Gadgets & cameras"],
    "LEGO & Toys": ["LEGO", "Toys & collectables"],
    "Tools & Garden": ["Tools & DIY", "Garden & outdoors", "Farm & fuel"],
    "Holidays & Experiences": ["Holidays & experiences", "Concerts, sport & events"],
    "Cars": ["Cars", "Vans & campers", "Motorbikes & e-bikes"],
}
GAME = re.compile(
    r"instant|\bspin\b|wheel|scratch|fortunes?|pong|pinball|pirate|plinko|zlinko|\bdrop\b|\bslots?\b|\bgames?\b|\biw\b|clear-?out|every ticket|every time|mystery|"
    r"treasure|bingo|\bladder\b|high roll|50/50|stash|\bvault\b|\bsack\b|\blucky\b|\briches|end prize|main prize|\bheist|\bbully.s\b|prize pool|\bpenny\b|naughty or nice|end draw", re.I)
# The prize is a place in other draws, so any pounds or car in the name belong to those draws and not to this one.
ENTRIES = re.compile(
    r"\bwin\s+(?:x\s?)?\d[\d,]*\s*x?\s*(?:free\s+)?(?:tickets?|entries)\s+into\b|"
    r"\b\d[\d,]*\s+(?:free\s+)?entries\s+(?:in|into|to|for)\s|"
    r"\bwin\s+\d[\d,]*\s+(?:(?!only\b|max\b|just\b|limited\b|\d)[\w£&'’-]+\s+){1,4}entries\b|"
    r"\b(?:an?|free)\s+(?:entry|ticket)\s+(?:in)?to\s+(?:all|every|each)\b|"
    r"\bpass\b.{0,20}\b(?:ticket|entry)\s*=\s*\d+\s+chances", re.I)
CASH_FIRST = re.compile(r"^(?:win\s+)?£[\d,.]+\s?[km]?\s+(?:tax[- ]?free\s+)?cash\b", re.I)


def categorise(title: str, default: str = "Other", game: bool = False) -> str:
    """game: the page itself says there are instant prizes, whatever the title is called."""
    if ENTRIES.search(title):
        return "Site credit & tickets"
    if CASH_FIRST.search(title):
        return "Cash"
    for name, rx in RULES:
        if rx.search(title):
            return name
    if default in ("Other", "Cash") and (game or GAME.search(title)):
        return "Instant-win games"
    return default if default in CATEGORIES else "Other"


def translate(saved: list[str]) -> list[str]:
    """A category filter saved by an earlier version, in today's names."""
    out: list[str] = []
    for name in saved:
        out += RENAMED.get(name, [name])
    return [c for c in CATEGORIES if c in out]
