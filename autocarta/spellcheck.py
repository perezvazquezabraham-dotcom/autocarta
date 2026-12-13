"""Offline Spanish / Mexican gastronomy spell-check for AutoCarta dish names.

Stdlib-only, deterministic and fully offline.  Designed for *high precision*:
a word is flagged as a typo only when it is a close (Damerau-Levenshtein
distance 1-2) misspelling of a well-known culinary word, so house brand names
and legitimate borrowed words are not spammed.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from functools import lru_cache
from typing import Iterable, Optional


_DICT_RAW = """
panaderia pan gourmet muffin muffins galleta galletas canilla canillas gelatina
jugo jugos natural naturales paraíso paraiso detox energy citrux rey body light super súper
verde omelette omelettes omelet claras revueltas revuelto atun atunes salmon
salmones toast toasts hotcake hotcakes brioche plato frutas mixtas mixta mixto
bowl avena dragon fruit frito fritos frita fritas huevo huevos ranchero
rancheros albanil albañil norteño norteños norteña norteñas machaca jarocha
jarochos mexicana mexicano barroco barrocos jumbo motuleño motuleños ahogado
ahogados señor quiche lorraine poblano poblanos tortilla tortillas espanola
española fritata frittata griega griego frances francesa capricho chef mixtos
costalito chilaquil chilaquiles pollo pollos roll campos campirano enfrijolada
enfrijoladas enchilada enchiladas mole suiza suizas atlixqueña atlixqueñas
encacahuatado encacahuatadas tres salsas keto yucateco yucatecos morita
panino panini sandwich sandwiches cubano club montecristo monte cristo
arrachera arracheras alambre roast beef nuevo panadería chalupa chalupas tabla
tablas quesos papas especiales papas a la francesa sopa sopas cebolla cebollas
crema cilantro consomé choclo fideo seco ensalada ensaladas pera arándanos
arándano mandarina cabra queso lasagna lasaña fettuccini fetuccini espagueti
espaghetti bolognesa bolognese carbonara rabiata arrabbiata hamburguesa bbq
autor pechuga pechugas plancha cordon blue teriyaki tampiqueña pescado
pescados empapelado salmon a la toscana toscana poke veracruzana refresco
normal premium embotellada naranjada limonada limón limones limonada rosa té
traditional tradicional vaso leche caliente frío fria frío fria calientes
jamaica horchata jarra pepino pepinos cerveza cervezas espresso expreso
macchiato americano cappuccino capuchino capuchinos cappuccinos
saborizado saborizada cacao moka mocha matcha chai tisana jocotepec paso oveja
malvavisco malvaviscos sodas italianas italiana taro arroz arroz con leche
carajillo tonic irlandes irlandés pastel pasteles fresa sinfonía rebanada
cheesecake flan flanes variedad sabores strudel manzana helado
helados sencillo sencilla extra individual compartir cortado flat white
café cafes cafe lechero baseball
brasa asado asada asados asadas horno parrilla grill ahumado ahumada marinado
marinada relleno rellena rellenos gratinado dente doble dobles casera casero
casa culinaria especialidad especialidades europeas clásicos clásico viejo
leyenda leyendas desayunos desayuno comida cena platillo plato porcion porción
orden media ordenes gourmet light dietetico dietético saludable vegetariano
vegano hongo hongos champiñon champiñones trufa aceituna aceitunas aceite
vinagre mostaza mayonesa catsup ketchup sal pimienta azúcar azucar miel jarabe
maple mantequilla requesón parmesano mozzarella cheddar gouda brie feta azul
roquefort provolone monterey fundido fundida
chilaquiles rancheros suizos enchiladas suizas verdes rojas blancas salsa
salsas chipotle chipotles adobo adobada adobado guajillo ancho pasilla habanero
serrano jalapeño jalapeños chile chiles guacamole aguacate aguacates pico gallo
frijol frijoles frijolada garbanzos lentejas soya tofu elote elotes maiz maíz
jitomate jitomates tomate tomates papa papas zanahoria apio lechuga espinaca
espinacas cilantro perejil ajo chicharos guisantes pepino plátano banana mango
guayaba papaya piña pineapple fresas frambuesa mora zarzamora uva pasas naranja
mandarinas limas jícama coco coconuts
res vacuno cerdo puerco lomo falda flanco filete filetes bistec churrasco
costilla costillas cabrito cordero ternera higado hígado riñon lengua menudo
pozole birria barbacoa carnitas chicharron chicharrones tocino chorizo
longaniza salchicha salchichas milanesa muslo muslos pierna alas hígado
langosta langostino langostinos pulpo calamar calamares ostion ostiones ostra
mejillon almeja sardina bacalao tilapia huachinango pargo rodaballo lenguado
trucha arenque anchoa
café con leche americano espresso macchiato capuchino moka latte lattes te
té chai matcha tisana helada helado chocolate chocolates cacao vainilla canela
horchata jamaica limonada naranjada agua aguas refresco refrescos soda sodas
cerveza chela vino tinto blanco rosado licor licores tequila mezcal whiskey
whisky vodka ron ginebra gin brandy coñac cognac martini margarita mojito
daiquiri cosmopolitan tonic sprite fanta
pastel tarta tartas pay pie brownie sundaes gelato sorbete nieve gelatina
crema chantilly merengue crep crepas waffle waffles bagel bagels focaccia
ciabatta telera bolillo bolillos concha conchas cuernos croissant croissants
mollete molletes pancake pancakes tostada tostadas brindis baguette
ml g gr kg oz pz pza pzas lt cc lb cucharada cucharadita taza pizca
de del con sin para por una uno unas unos la el los las y o bien mas más
poco mucho muy todo toda todos todas otro otra otros otras
natural fresca fresco frescos suave crocante dorado dorada dorados doradas
tierno tierna jugoso jugosa crujiente ligero ligera espeso espesa caliente
templado frío helado congelado deshidratado liofilizado
jamón salmón camarón chicharrón piñón azúcar limón atún arándano consomé
sándwich panela taco tacos quesadilla quesadillas tamal
tamales pipián pepita pepitas jitomate jitomates frijol frijoles mayonesa
mostaza ajillo
achiote ajonjolí almendra almendras albahaca achiotes chayote chayotes nopal
nopales huauzontle quelites verdolagas xoconostle guajillos chilhuacle
chilaca manzano habanero habaneros tabasco moritas pasillas mulatos güero
pimiento pimientos pimentón paprika curry cúrcuma jengibre azafrán cardamomo
clavo anís morena mascabado piloncillo manteca mantequilla margarina oliva
olivas vinagreta aderezo molcajete comal sartén cacerola olla vaporera
cuchara cucharón cucharadita cucharada taza pizca puñado litro litros
mililitro mililitros onza onzas libra libras kilo kilos gramo gramos
albóndiga albóndigas salchichas chorizos jamones panceta lomo lomitos
solomillo entrecot escalope schnitzel milanesas churrascos parrillada corte
cortes chuletas chuleta menudencias tripas boquerones anchoa anchoas
sardinas bonito dorado dorada corvina robalo pagre gambas bogavante
cangrejo cangrejos jaiba jaibas pulpos sepia mejillones almejas ostras
vieira vieiras caracol caracoles fletán halibut truchas esturión caviar
huevas botargo requesón ricotta cottage yogur yogurt kefir cuajada jocoque
añejo cotija cabrales gorgonzola emmental swiss parmigiano pecorino burrata
mascarpone neufchatel baguettes bolillos teleras conchas cuernos croissants
challah pretzel bagels pita naan totopos rosca roscón mantecado polvorón
mazapán turrón oblea obleas fideos cabellín tagliatelle canelones cannelloni
fusilli rigatoni linguini spaghetti orzo cuscús quinoa amaranto trigo cebada
centeno mijo atole champurrado aguas horchatas jamaicas tés
cappuccinos cortaditos carajillos irlandesas vodkas ginebras whiskys bourbon
scotch jerez sherry portos vinos espumoso champán champagne cava sidra chelas
michelada sodas colas hielo cubitos toronja pomelo batido licuado smoothie
shake frappé granizado coctel cocteles margaritas mojitos daiquiris negroni
mimosa sangría piña colada maraschino curacao campari bitter ginger
endulzante stevia natillas custard budín pudding sundaes cookies cupcake
cupcakes panqué bizcocho bizcochos queque cajeta arequipe manjar mermelada
jalea marshmallow crema batida nata tres leches condensada evaporada
cocinar hornear freír asar hervir saltear cocer reposar marinar adobar
empanizar gratinar rellenar trinchar filetear picar rallar exprimir colar
tamizar batir amasar estirar enrollar doblar decorar emplatar servir
porcionar enfriar calentar recalentar descongelar escurrir secar moler licuar
procesar mezclar integrar agregar añadir verter espolvorear rociar cubrir
envolver atar bridar sellar dorar flamear desglasar reducir espesar ligar
montar desmontar cortar rebanar rodaja trozo pedazo ración unidad pieza
templado tibio horneado cocido hervido blanqueado salteado gratinado
empanizado cremoso cremosa salado salada picante amargo ácido agrio
aromático aromática artesanal orgánico orgánica vegetariana vegana dietética
pequeño pequeña mediano grande
torta tortas rojo roja rojos rojas molote molotes cholula fajita fajitas
gringa gringas costra costras tlacoyo tlacoyos picadita picaditas cecina
paq ind poblana poblanas cuetzalan xex
frutos frutas rojos rojas chilaquiles enchiladas huauzontle huitlacoche molotes
tetelas guajolote cecina arrachera machaca chicharron totopos tlalpeño zacatlán
teziutlán pueblito horchata jamaica tamarindo mezcalinas cantarito michelado
chelado capuchino frappé moka chai matcha hotcakes panadería granola rebanada
porción paquete sencillo doble lechero espagueti peperoncino camarón frijoles
guarnición quesadilla picaditas tripueblito divorciados rancheros motuleños
petroleros tarascos barrocos aporreados entomatadas enfrijoladas veracruzana
veracruzano albañil nopal nopales rajas pipián mole pozole consomé caldo
caldillo epazote chipotle champiñones longaniza tlalitos requesón panela
manchego oaxaca cotija aguacate guacamole cilantro cebolla jitomate calabaza
ejote garbanzo elote tostadas tacos birria fajitas gringa hamburguesa club
sándwich omelette waffles crepas molletes torta baguette ciabatta panini
croissant muffin bisquet concha churros helado gelatina flan pastel brownie
nieve licuado malteada limonada naranjada refresco agua jarra copa vaso
botella cerveza cheve chela clamato margarita colada carajillo expreso
espresso americano latte cacao chocolate té tisana infusión desayunos comidas
bebidas cenas postres sopas pastas cortes ensaladas entradas especial especiales
especialidades clásicos tradicionales regional mexicanos gourmet natural
naturales extras salsas crema queso pollo huevos res cerdo jamón tocino
chorizo salchicha atún salmón pescado mariscos carne filete pechuga costilla
chamorro milanesa tampiqueña parrillada platillos individual chico mediano
grande familiar media orden piezas pzas pza pz ml gr kg lt pax nuestro nuestra
fruta fruto huerto huerta agrega chilaco chilacos tlayoyo tlayoyos tortita
tortitas clara santa santo mezcalina xalapa puebla veracruz chipilo atlixco
cazuela temporada estrellado estrellados pochado pochados benedictino benedictinos
ejecutivo ejecutiva infantil combinado combinados surtido surtida triple adicional
e u sinfonía paraíso súper francés clásica yucateca oaxaqueño oaxaqueña divorciado
campesino campesina granjero vaquero caballo maracuyá maracuya leña carbón montado
montados florentino florentinos campestre rústico rústica
azteca aztec gordita gorditas maya tolteca huasteca huasteco mixteca mixteco zapoteca zapoteco tlaxcalteca criollo criolla serrana tapatio tapatío tapatia tapatía costeño costeña regio regia sonorense chihuahuense
cortesía consumo mesa mesas tazas descafeinado descafeinada descafeinados refill
incluye incluyen incluido incluida incluidos incluidas acompañado acompañada acompañados acompañadas
servido servida servidos servidas elegir elección opción opciones gusto cambio cambios
persona personas disponibilidad sujeto sujeta horario horarios iva propina aplican restricciones
mínimo mínima máximo máxima exclusivo exclusiva promoción promociones vigencia válido válida
gratis gratuito gratuita calidad tostado tostada mezcla toque toques aroma cuerpo origen región
preparado preparada hecho hecha momento día días tarde noche mañana semana solo únicamente
también además entre sobre bajo hasta desde según cada cualquier alguno alguna algunos algunas
ninguno ninguna puede pueden puedes pide pídelo prueba disfruta pregunta consulta solicita
contiene alérgenos gluten lácteos ingredientes ingrediente descripción contenido calorías kcal
tamaño tamaños favorito favoritos recomendado recomendada sugerencia edición limitada regular
entera entero deslactosada deslactosado batida batido espolvoreado espolvoreada caramelizado
caramelizada glaseado glaseada bañado bañada cubierto cubierta envuelto envuelta elaborado
elaborada selección receta auténtico auténtica estilo tipo base capa capas gotas chorrito
hojas ramita gajos cubos tiras láminas medallón medallones postre bebida alimento alimentos
menú carta servicio atención cliente clientes comensal comensales barra cocina piedra vapor
rompope mocachino moccachino caramel caramelo avellana avellanas amaretto agave splenda oscuro oscura
semiamargo semiamarga betabel melón sandía kiwi durazno ciruela higo granada pistache pistaches
chía linaza integral multigrano masa madre harina combo combos almuerzo merienda ave aves
pavo pato dos tres cuatro cinco seis siete ocho nueve diez primera segunda tercera primero
segundo tercero mitad triples sabor sabores temperatura
refrito asadero morada picada picosita chícharo codillo macha vegetal cambray deshebrado deshebrada
"""


def _strip_accents(value: str) -> str:
    """Return ``value`` without combining accents (ñ -> n, ü -> u, ...)."""
    return "".join(
        ch for ch in unicodedata.normalize("NFD", value)
        if unicodedata.category(ch) != "Mn"
    )


def _canonical_map():
    mapping = {}
    for word in _DICT_RAW.split():
        word = word.lower()
        key = _strip_accents(word)
        if not key:
            continue
        if key not in mapping or (word != key and mapping[key] == key):
            mapping[key] = word
    return mapping


# stripped-form -> correctly accented display form (e.g. "jamon" -> "jamon"
# stays plain, "salmón" -> "salmón").  Built once at import.
_CANON = _canonical_map()
_DICT_STRIPPED = frozenset(_CANON)


# High-confidence, very common culinary words eligible for fuzzy typo matching.
_CORE_RAW = """
omelette chilaquiles aguacate aguacates espinaca espinacas enfrijolada
enfrijoladas mollete molletes capuchino capuchinos arrachera arracheras
machaca panela enchilada enchiladas chalupa chalupas quesadilla quesadillas
taco tacos tamal tamales pozole birria barbacoa carnitas chicharrón
chicharrones salsa salsas guacamole mole pipián pepita pepitas jitomate
jitomates tomate tomates cebolla cebollas cilantro perejil limón
limones naranja naranjas mandarina plátano plátanos mango manzana manzanas
pera peras fresa fresas piña pineapple papaya guayaba arándano arándanos
mora frambuesa uva coco pepino pepinos zanahoria apio lechuga lechugas
elote elotes maíz frijol frijoles garbanzo garbanzos lentejas arroz
pollo pollos pechuga pechugas muslo pierna alas huevo huevos claras yema
revuelto revueltos ranchero rancheros frito fritos frita fritas asado
asada horno plancha parrilla atún atunes camarón camarones pulpo calamar
langosta ostión pescado pescados tilapia bacalao queso quesos crema
mantequilla leche requesón pan panes tortilla tortillas tostada tostadas
bolillo bolillos telera baguette brioche muffin muffins galleta galletas
croissant panino panini sándwich club hamburguesa hotcake hotcakes waffle
crepa crepas fritata frittata quiche pasta pastas espagueti fetuccini
fettuccini lasagna lasaña ravioli macarrón penne risotto paella mole
poblano poblana suiza verde roja blanca chipotle guajillo ancho pasilla habanero
serrano jalapeño chile chiles ajillo ajo adobo adobada marinado relleno café
espresso americano macchiato moka latte lattes té chai matcha tisana
chocolate cacao horchata jamaica limonada naranjada refresco cerveza vino
tequila mezcal pastel pasteles flan helado helados gelato brownie pay pie
tarta strudel manzana dulce dulces casera casero natural fresco frescos
ranchera mexicana española francesa griega cubano italiana
molote molotes fajita fajitas tlacoyo tlacoyos picadita picaditas cecina
frutos frutas rojos rojas petroleros petrolero chilaca chilacas nuestro nuestra
ejote elote pax pan pay horchata jamaica tamarindo cantarito michelado chelado
huauzontle huitlacoche molotes tetelas guajolote totopos tlalpeño zacatlán
teziutlán pueblito panadería granola rebanada porción paquete sencillo doble
lechero peperoncino camarón frijoles guarnición quesadilla picaditas
tripueblito divorciados motuleños tarascos aporreados entomatadas veracruzana
albañil nopal nopales rajas pipián pozole consomé caldo caldillo epazote
champiñones longaniza tlalitos requesón panela manchego cotija aguacate
guacamole jitomate calabaza garbanzo birria fajitas gringa hamburguesa sándwich
omelette waffles crepas molletes baguette ciabatta panini croissant muffin
bisquet concha churros gelatina brownie licuado malteada jarra botella cheve
chela clamato margarita colada carajillo expreso espresso americano latte
chocolate tisana infusión postres pastas cortes ensaladas entradas especiales
especialidades especial clásicos tradicionales mexicanos gourmet naturales extras
ensalada chamorro costilla salchicha mariscos pescado familiar mediano grande
sinfonía oveja nieve jocotepec paraíso súper francés
"""


def _core_map():
    mapping = {}
    for word in _CORE_RAW.split():
        word = word.lower()
        key = _strip_accents(word)
        if key:
            mapping.setdefault(key, word)
    return mapping


_CORE = _core_map()
_CORE_BY_LEN = {}
for _k in _CORE:
    _CORE_BY_LEN.setdefault(len(_k), []).append(_k)
for _bucket in _CORE_BY_LEN.values():
    _bucket.sort()


_VALID_ACCENTED = frozenset(
    word.lower()
    for word in (_DICT_RAW + " " + _CORE_RAW).split()
    if _strip_accents(word.lower()) != word.lower()
)


_ENGLISH_MENU_WORDS = frozenset("""
and bean beans beef breast bread butter cheddar cheese chicken chocolate coffee
cream crust cupcake cupcakes dessert desserts dinner fish flour fries from fruit
french green grilled house ice jam lemon melted milk muffin muffins mushroom
mushrooms oil omelet onion orange pancake pancakes pepper pie pork potato pudding
rice red salad sandwich sausage shrimp soup special skirt steak strawberry sugar
sweet tea tomato tuna turkey vanilla vegetable vegetables with without two pcs
piece pieces slice slices of
""".split())


_ENGLISH_MARKERS = frozenset({
    "and", "with", "from", "of", "bean", "cheese", "chicken", "cream", "pepper",
    "red", "green", "salad", "soup", "special", "steak", "breast", "melted", "tuna",
})


def _accepted_forms():
    base_words = set(_DICT_STRIPPED) | set(_CORE) | set(_ENGLISH_MENU_WORDS)
    forms = set(base_words)
    for word in list(base_words):
        forms.add(word + "s")
        forms.add(word + "es")
        if word.endswith("o"):
            forms.add(word[:-1] + "a")
            forms.add(word[:-1] + "as")
        elif word.endswith("a"):
            forms.add(word[:-1] + "o")
            forms.add(word[:-1] + "os")
        stem = word[:-1] if word.endswith("s") else word
        for suffix in ("ito", "ita", "itos", "itas", "cito", "cita", "citos", "citas"):
            forms.add(stem + suffix)
            forms.add(word + suffix)
        if len(stem) >= 4 and stem[-1] in "aoe" and stem[-2] not in "cg":
            vstem = stem[:-1]
            for suffix in ("ito", "ita", "itos", "itas"):
                forms.add(vstem + suffix)
    return frozenset(forms)


_ACCEPTED = _accepted_forms()


# Frequent misspellings whose edit distance to the canonical form exceeds the
# fuzzy threshold; kept as exact aliases so precision stays high.
_ALIASES = {
    "omellet": "omelette",
    "omlette": "omelette",
    "omlett": "omelette",
    "omeletes": "omelette",
}


_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


@lru_cache(maxsize=32768)
def _osa(a: str, b: str, max_dist: int) -> int:
    """Optimal-string-alignment Damerau-Levenshtein, capped at ``max_dist``.

    Adjacent transpositions cost 1 (chilaqiles -> chilaquiles).  Returns
    ``max_dist + 1`` when the true distance exceeds the cap.
    """
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    cap = max_dist + 1
    prev2 = None
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        ca = a[i - 1]
        cur = [i] + [0] * lb
        row_min = i
        for j in range(1, lb + 1):
            cb = b[j - 1]
            cost = 0 if ca == cb else 1
            value = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if (i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb):
                value = min(value, prev2[j - 2] + 1)
            cur[j] = value
            if value < row_min:
                row_min = value
        if row_min > max_dist:
            return cap
        prev2, prev = prev, cur
    return prev[lb] if prev[lb] <= max_dist else cap


def _match_case(sample: str, value: str) -> str:
    if sample.isupper():
        return value.upper()
    if sample[:1].isupper():
        return value[:1].upper() + value[1:]
    return value


def _extra_key(extra_vocab: Optional[Iterable[str]]):
    if not extra_vocab:
        return frozenset()
    return frozenset(_strip_accents(str(w).lower()) for w in extra_vocab)


def _catalog_key(catalog_vocab: Optional[Iterable[str]]):
    """Tokenize full dish names into single accent-stripped words (>= 3 chars)."""
    if not catalog_vocab:
        return frozenset()
    tokens = set()
    for entry in catalog_vocab:
        if not entry:
            continue
        for match in _TOKEN_RE.finditer(str(entry)):
            token = _strip_accents(match.group(0).lower())
            if len(token) >= 3:
                tokens.add(token)
    return frozenset(tokens)


def _is_catalog_inflection_or_cognate(a: str, b: str) -> bool:
    a, b = _strip_accents(a.lower()), _strip_accents(b.lower())
    if not a or not b or a == b:
        return False
    endings = ("as", "os", "es", "s", "a", "o", "e")
    for suffix in endings:
        if ((a.endswith(suffix) and a[:-len(suffix)] == b)
                or (b.endswith(suffix) and b[:-len(suffix)] == a)):
            return True
    all_endings = ("", *endings)
    for suffix in all_endings:
        root_a = a[:-len(suffix)] if suffix and a.endswith(suffix) else a
        if len(root_a) < 4:
            continue
        for other_suffix in all_endings:
            root_b = b[:-len(other_suffix)] if other_suffix and b.endswith(other_suffix) else b
            if root_a == root_b:
                return True
    return False


def _is_exact_plural_pair(a: str, b: str) -> bool:
    """True solo cuando a y b son singular/plural exactos (-s / -es), no typos."""
    a, b = _strip_accents(a.lower()), _strip_accents(b.lower())
    if not a or not b or a == b or min(len(a), len(b)) < 4:
        return False
    return (
        a + "s" == b or b + "s" == a
        or a + "es" == b or b + "es" == a
    )


def _suggest_close(base: str, extra: frozenset, catalog: frozenset) -> list:
    """difflib sobre el vocabulario completo (incluidos tokens del catalogo)."""
    known = set(_DICT_STRIPPED) | set(_CORE) | set(_ENGLISH_MENU_WORDS) | set(extra)
    words = {
        word for word in known | set(catalog)
        if word and " " not in word
    }
    matches = difflib.get_close_matches(base, words, n=3, cutoff=0.84)
    return [
        word for word in matches
        if word != base and (
            (word in known and not _is_exact_plural_pair(base, word))
            or (word not in known and not _is_catalog_inflection_or_cognate(base, word))
        )
    ]


def _suggest_candidates(base: str, max_dist: int):
    """Return (distance, display) core candidates sorted best-first."""
    found = []
    n = len(base)
    lengths = range(max(1, n - max_dist), n + max_dist + 1)
    for length in lengths:
        for cand in _CORE_BY_LEN.get(length, ()):
            if cand[0] != base[0]:
                continue
            distance = _osa(base, cand, max_dist)
            if 0 < distance <= max_dist:
                found.append((distance, _CORE[cand]))

    if not found and n > 1:
        second = base[1]
        first = base[0]
        for length in lengths:
            for cand in _CORE_BY_LEN.get(length, ()):
                if len(cand) < 2 or cand[0] != second or cand[1] != first:
                    continue
                distance = _osa(base, cand, max_dist)
                if 0 < distance <= max_dist:
                    found.append((distance, _CORE[cand]))

    found = [
        (distance, display) for distance, display in found
        if not _is_exact_plural_pair(base, display)
    ]
    found.sort(key=lambda item: (item[0], item[1]))
    return found


@lru_cache(maxsize=8192)
def _check_cached(text: str, extra: frozenset,
                  catalog: frozenset = frozenset()) -> dict:
    flags = []
    typo_count = 0
    accent_count = 0
    tokens = [_strip_accents(word.lower()) for word in _TOKEN_RE.findall(text)]
    english_title = not _ENGLISH_MARKERS.isdisjoint(tokens)

    for match in _TOKEN_RE.finditer(text):
        word = match.group(0)
        base = _strip_accents(word.lower())
        if not base or len(base) <= 2:
            continue

        if base in extra or base in _ACCEPTED:
            canonical = _CANON.get(base)
            if (
                canonical is not None
                and word.lower() != canonical
                and word.lower() not in _VALID_ACCENTED
                and not english_title
            ):
                flags.append({
                    "word": word,
                    "start": match.start(),
                    "end": match.end(),
                    "severity": "accent",
                    "suggestions": [_match_case(word, canonical)],
                })
                accent_count += 1
            continue

        alias = _ALIASES.get(base)
        if alias is not None:
            flags.append({
                "word": word,
                "start": match.start(),
                "end": match.end(),
                "severity": "typo",
                "suggestions": [_match_case(word, alias)],
            })
            typo_count += 1
            continue

        # BH-001: en español ninguna palabra empieza con "rr" (dedo doble al
        # escribir rancheros/rojos/rellenos); las "rr" válidas van en medio
        # (arroz, arrachera, churros, chicharrón). Solo se marca si al colapsar
        # la "rr" inicial queda una palabra conocida: cero falsos positivos en
        # marcas y en vocabulario legítimo.
        if base.startswith("rr"):
            collapsed = "r" + base.lstrip("r")
            if collapsed in _ACCEPTED or collapsed in _CORE or collapsed in extra or collapsed in catalog:
                display = _CANON.get(collapsed) or _CORE.get(collapsed) or collapsed
                suggestion = _match_case(word, display)
                if suggestion.lower() != word.lower():
                    flags.append({
                        "word": word,
                        "start": match.start(),
                        "end": match.end(),
                        "severity": "typo",
                        "suggestions": [suggestion],
                    })
                    typo_count += 1
                    continue

        max_dist = 1 if len(base) < 6 else 2
        candidates = _suggest_candidates(base, max_dist)
        if not candidates:
            if len(base) < 5:
                continue
            displays = _suggest_close(base, extra, catalog)
        else:
            best_distance = candidates[0][0]
            if best_distance >= 2:
                closest = [c for c in candidates if c[0] == best_distance]
                if len(closest) != 1 or len(base) < 6:
                    continue
            displays = [display for _, display in candidates[:3]]

        suggestions = [
            _match_case(word, display)
            for display in displays
            if display.lower() != word.lower()
        ]
        if not suggestions:
            continue
        flags.append({
            "word": word,
            "start": match.start(),
            "end": match.end(),
            "severity": "typo",
            "suggestions": suggestions,
        })
        typo_count += 1

    return {
        "text": text,
        "has_issues": bool(flags),
        "typo_count": typo_count,
        "accent_count": accent_count,
        "flags": flags,
    }


def check_dish_name(text: str, extra_vocab: Optional[Iterable[str]] = None,
                    catalog_vocab: Optional[Iterable[str]] = None) -> dict:
    """Check a single dish name for typos and missing Spanish accents."""
    value = text if isinstance(text, str) else ("" if text is None else str(text))
    return _check_cached(value, _extra_key(extra_vocab), _catalog_key(catalog_vocab))


def check_dish_batch(rows: list, name_key: str = "display_name",
                     extra_vocab: Optional[Iterable[str]] = None,
                     catalog_vocab: Optional[Iterable[str]] = None) -> dict:
    """Check a batch of dish-name rows, keyed by ``name_key``."""
    extra = _extra_key(extra_vocab)
    catalog = _catalog_key(catalog_vocab)
    by_index = {}
    flagged_count = 0
    for index, row in enumerate(rows):
        name = row.get(name_key, "") if isinstance(row, dict) else ""
        result = _check_cached(name if isinstance(name, str) else "", extra, catalog)
        by_index[index] = result
        if result["has_issues"]:
            flagged_count += 1
    return {
        "ok": True,
        "total": len(rows),
        "flagged_count": flagged_count,
        "by_index": by_index,
    }
