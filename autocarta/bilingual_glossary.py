"""Glosario gastronómico bilingüe offline ES <-> EN (100% stdlib, determinista).

Permite emparejar platillos entre cartas en Español e Inglés incluso cuando el
orden de los platillos, las preposiciones o la estructura gramatical cambian
(p. ej. ``"Jugo de Naranja Natural"`` <-> ``"Fresh Orange Juice"`` o
``"Chilaquiles Rojos con Pollo"`` <-> ``"Red Chilaquiles with Chicken"``).
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

_PAREN_RE = re.compile(r"\([^)]*\)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")

# Conectores y preposiciones en Español e Inglés que no aportan identidad culinaria
_STOPWORDS: frozenset[str] = frozenset({
    # Español
    "de", "del", "la", "las", "los", "el", "con", "sin", "y", "e", "o", "u",
    "en", "al", "a", "por", "para", "un", "una", "unos", "unas", "su", "sus",
    "tu", "tus", "mi", "mis", "sobre", "entre", "hasta", "desde", "como",
    "tipo", "estilo", "nuestro", "nuestra", "nuestros", "nuestras",
    # Inglés
    "the", "of", "with", "without", "and", "or", "in", "on", "to", "for",
    "from", "by", "at", "a", "an", "our", "your", "style", "served", "topped",
    "side", "choice", "over", "into",
})

# Nombres propios culinarios invariantes (platillos e ingredientes mexicanos / internacionales)
# Reciben un peso superior y un bonus cuando coinciden en ambos idiomas.
INVARIANT_CULINARY_TERMS: frozenset[str] = frozenset({
    "chilaquiles",
    "enchiladas",
    "enfrijoladas",
    "enmoladas",
    "entomatadas",
    "molletes",
    "quesadillas",
    "sincronizadas",
    "tacos",
    "tamales",
    "guacamole",
    "mole",
    "pozole",
    "birria",
    "machaca",
    "panela",
    "chorizo",
    "nopal",
    "nopales",
    "tlacoyo",
    "tlacoyos",
    "molote",
    "molotes",
    "picadita",
    "picaditas",
    "sope",
    "sopes",
    "huarache",
    "huaraches",
    "gordita",
    "gorditas",
    "chalupa",
    "chalupas",
    "memela",
    "memelas",
    "cecina",
    "tasajo",
    "cochinita",
    "pibil",
    "carnitas",
    "barbacoa",
    "pastor",
    "suadero",
    "chicharron",
    "tinga",
    "rajas",
    "huitlacoche",
    "epazote",
    "chipotle",
    "jalapeno",
    "habanero",
    "serrano",
    "poblano",
    "oaxaca",
    "cotija",
    "manchego",
    "cheddar",
    "mozzarella",
    "parmesano",
    "gouda",
    "provolone",
    "brie",
    "horchata",
    "jamaica",
    "tamarindo",
    "margarita",
    "mezcal",
    "tequila",
    "paloma",
    "michelada",
    "mojito",
    "daiquiri",
    "sangria",
    "piña colada",
    "espresso",
    "latte",
    "cappuccino",
    "capuchino",
    "americano",
    "macchiato",
    "mocha",
    "moka",
    "frappe",
    "matcha",
    "chai",
    "tisana",
    "croissant",
    "baguette",
    "ciabatta",
    "chapata",
    "brioche",
    "bagel",
    "panini",
    "waffle",
    "Hot cake",
    "crepa",
    "omelette",
    "quiche",
    "carpaccio",
    "ceviche",
    "aguachile",
    "tiramisu",
    "brownie",
    "cheesecake",
    "flan",
    "churro",
    "churros",
    "cajeta",
    "nutella",
    "granola",
    "quinoa",
    "hummus",
    "pesto",
    "lasagna",
    "lasana",
    "ravioli",
    "fetuccini",
    "fettuccine",
    "spaghetti",
    "espagueti",
    "pizza",
    "burrito",
    "burritos",
    "fajitas",
    "nachos",
})

# Conceptos culinarios bilingües: (concept_id, weight, (sinónimos ES/EN...))
# weight > 1.0 = sustantivo/ingrediente principal; weight < 1.0 = modificador/tamaño/estado
_CONCEPT_GROUPS: tuple[tuple[str, float, tuple[str, ...]], ...] = (
    # --- Huevos y desayuno ---
    ("huevos", 1.2, ("huevo", "huevos", "egg", "eggs", "blanquillo", "blanquillos")),
    ("ranchero", 1.1, ("ranchero", "rancheros", "ranchera", "rancheras")),
    ("revuelto", 1.0, ("revuelto", "revueltos", "revuelta", "revueltas", "scrambled")),
    ("estrellado", 1.0, ("estrellado", "estrellados", "sunny side up", "over easy", "fried egg", "fried eggs")),
    ("pochado", 1.0, ("pochado", "pochados", "escalfado", "escalfados", "poached")),
    ("divorciado", 1.1, ("divorciado", "divorciados", "divorced")),
    ("motuleno", 1.1, ("motuleno", "motulenos", "motulena")),
    ("ahogado", 1.0, ("ahogado", "ahogados", "ahogada", "ahogadas", "drowned")),
    ("omelette", 1.25, ("omelette", "omelet", "omelettes", "omelets", "tortilla de huevo")),
    ("pancake", 1.2, ("pancake", "pancakes", "hot cake", "hot cakes", "hotcake", "hotcakes")),
    ("waffle", 1.2, ("waffle", "waffles", "gofre", "gofres")),
    ("pan_frances", 1.2, ("pan frances", "french toast")),
    ("crepa", 1.2, ("crepa", "crepas", "crepe", "crepes")),
    ("avena", 1.15, ("avena", "oatmeal", "oats", "porridge")),
    ("cereal", 1.1, ("cereal", "cereales", "granola")),

    # --- Carnes y proteínas ---
    ("pollo", 1.2, ("pollo", "pollito", "chicken", "poultry")),
    ("pechuga", 1.15, ("pechuga", "pechugas", "breast", "chicken breast")),
    ("alitas", 1.15, ("alita", "alitas", "wing", "wings", "chicken wings")),
    ("res", 1.2, ("res", "beef", "carne de res", "steak", "bistec", "filete")),
    ("arrachera", 1.25, ("arrachera", "skirt steak", "flank steak", "hanger steak")),
    ("rib_eye", 1.25, ("rib eye", "ribeye", "ojo de bife")),
    ("sirloin", 1.25, ("sirloin", "top sirloin")),
    ("new_york", 1.25, ("new york", "ny strip")),
    ("filete_mignon", 1.25, ("filete mignon", "filet mignon", "tenderloin", "medallon", "medallones")),
    ("cerdo", 1.2, ("cerdo", "puerco", "lechon", "pork")),
    ("costilla", 1.2, ("costilla", "costillas", "rib", "ribs", "short ribs")),
    ("chuleta", 1.2, ("chuleta", "chuletas", "pork chop", "pork chops", "chop", "chops")),
    ("jamon", 1.15, ("jamon", "ham", "prosciutto", "serrano ham", "jamon serrano")),
    ("tocino", 1.15, ("tocino", "tocineta", "bacon", "panceta")),
    ("salchicha", 1.15, ("salchicha", "salchichas", "sausage", "sausages", "frankfurter")),
    ("pavo", 1.15, ("pavo", "pechuga de pavo", "turkey")),
    ("cordero", 1.2, ("cordero", "borrego", "lamb")),
    ("pato", 1.2, ("pato", "duck")),
    ("cecina", 1.3, ("cecina", "salted beef", "cured beef", "tasajo")),
    ("chorizo", 1.25, ("chorizo", "longaniza")),
    ("machaca", 1.3, ("machaca", "dried beef", "shredded dried beef")),
    ("birria", 1.3, ("birria",)),
    ("carnitas", 1.3, ("carnitas", "pulled pork")),
    ("cochinita", 1.3, ("cochinita", "cochinita pibil", "pibil")),
    ("barbacoa", 1.3, ("barbacoa", "bbq")),
    ("chicharron", 1.25, ("chicharron", "pork rind", "pork rinds", "chicharrones")),

    # --- Pescados y mariscos ---
    ("pescado", 1.2, ("pescado", "fish", "filete de pescado", "fish fillet")),
    ("camaron", 1.2, ("camaron", "camarones", "shrimp", "prawns", "prawn")),
    ("salmon", 1.25, ("salmon",)),
    ("atun", 1.2, ("atun", "tuna")),
    ("pulpo", 1.2, ("pulpo", "octopus")),
    ("calamar", 1.2, ("calamar", "calamares", "squid", "calamari")),
    ("langosta", 1.25, ("langosta", "lobster")),
    ("cangrejo", 1.2, ("cangrejo", "jaiba", "crab")),
    ("ostion", 1.2, ("ostion", "ostiones", "oyster", "oysters")),
    ("mejillon", 1.2, ("mejillon", "mejillones", "mussel", "mussels")),
    ("mariscos", 1.2, ("marisco", "mariscos", "seafood")),
    ("ceviche", 1.3, ("ceviche", "cebiche")),
    ("aguachile", 1.3, ("aguachile",)),

    # --- Lácteos y quesos ---
    ("queso", 1.15, ("queso", "quesos", "cheese", "cheeses")),
    ("queso_crema", 1.2, ("queso crema", "cream cheese", "philadelphia")),
    ("panela", 1.25, ("panela", "queso panela")),
    ("oaxaca", 1.25, ("oaxaca", "quesillo", "queso oaxaca", "string cheese")),
    ("cotija", 1.25, ("cotija", "queso cotija")),
    ("manchego", 1.25, ("manchego", "queso manchego")),
    ("cabra", 1.2, ("cabra", "queso de cabra", "goat", "goat cheese")),
    ("parmesano", 1.2, ("parmesano", "parmesan", "parmigiano")),
    ("mozzarella", 1.2, ("mozzarella",)),
    ("cheddar", 1.2, ("cheddar",)),
    ("suizo", 1.15, ("suizo", "suizos", "suiza", "suizas", "swiss")),
    ("gratinado", 1.0, ("gratinado", "gratinados", "gratinada", "gratinadas", "melted", "au gratin", "gratin")),
    ("leche", 1.15, ("leche", "milk")),
    ("crema", 1.1, ("crema", "cream", "sour cream", "crema acida")),
    ("mantequilla", 1.1, ("mantequilla", "butter")),
    ("yogurt", 1.15, ("yogurt", "yogur", "yoghurt")),

    # --- Verduras, legumbres y guarniciones ---
    ("aguacate", 1.2, ("aguacate", "avocado")),
    ("guacamole", 1.3, ("guacamole",)),
    ("frijoles", 1.15, ("frijol", "frijoles", "bean", "beans", "refritos", "refried beans", "black beans")),
    ("arroz", 1.15, ("arroz", "rice")),
    ("papas", 1.15, ("papa", "papas", "potato", "potatoes", "fries", "french fries", "papas a la francesa", "papas fritas", "hash brown", "hash browns")),
    ("camote", 1.2, ("camote", "sweet potato", "sweet potatoes")),
    ("cebolla", 1.1, ("cebolla", "cebollas", "onion", "onions")),
    ("tomate", 1.1, ("tomate", "jitomate", "tomates", "jitomates", "tomato", "tomatoes")),
    ("espinaca", 1.15, ("espinaca", "espinacas", "spinach")),
    ("champinon", 1.15, ("champinon", "champinones", "hongo", "hongos", "seta", "setas", "mushroom", "mushrooms", "portobello")),
    ("nopal", 1.25, ("nopal", "nopales", "cactus")),
    ("elote", 1.15, ("elote", "elotes", "maiz", "corn", "sweet corn")),
    ("calabaza", 1.15, ("calabaza", "calabacita", "calabacitas", "zucchini", "squash", "pumpkin")),
    ("flor_calabaza", 1.25, ("flor de calabaza", "squash blossom", "pumpkin flower")),
    ("pimiento", 1.1, ("pimiento", "pimientos", "morron", "bell pepper", "peppers", "pepper")),
    ("rajas", 1.2, ("raja", "rajas", "poblano strips", "roasted poblano")),
    ("chile", 1.1, ("chile", "chiles", "chili", "chilies", "chilli")),
    ("chipotle", 1.25, ("chipotle", "chipotles")),
    ("jalapeno", 1.25, ("jalapeno", "jalapenos")),
    ("habanero", 1.25, ("habanero", "habaneros")),
    ("poblano", 1.2, ("poblano", "poblanos", "poblana", "poblanas")),
    ("lechuga", 1.1, ("lechuga", "lechugas", "lettuce", "romaine")),
    ("pepino", 1.1, ("pepino", "pepinos", "cucumber")),
    ("zanahoria", 1.1, ("zanahoria", "zanahorias", "carrot", "carrots")),
    ("brocoli", 1.15, ("brocoli", "broccoli")),
    ("esparrago", 1.15, ("esparrago", "esparragos", "asparagus")),
    ("alcachofa", 1.2, ("alcachofa", "alcachofas", "artichoke", "artichokes")),
    ("ajo", 1.1, ("ajo", "ajos", "garlic")),
    ("cilantro", 1.1, ("cilantro", "coriander")),
    ("perejil", 1.1, ("perejil", "parsley")),
    ("albahaca", 1.1, ("albahaca", "basil")),
    ("aceituna", 1.1, ("aceituna", "aceitunas", "oliva", "olive", "olives")),

    # --- Platillos mexicanos e internacionales ---
    ("chilaquiles", 1.35, ("chilaquiles", "chilaquil")),
    ("enchiladas", 1.35, ("enchilada", "enchiladas")),
    ("enfrijoladas", 1.35, ("enfrijolada", "enfrijoladas")),
    ("enmoladas", 1.35, ("enmolada", "enmoladas")),
    ("entomatadas", 1.35, ("entomatada", "entomatadas")),
    ("molletes", 1.35, ("mollete", "molletes")),
    ("quesadillas", 1.35, ("quesadilla", "quesadillas")),
    ("sincronizadas", 1.35, ("sincronizada", "sincronizadas")),
    ("tacos", 1.35, ("taco", "tacos")),
    ("tamales", 1.35, ("tamal", "tamales")),
    ("mole", 1.35, ("mole",)),
    ("pozole", 1.35, ("pozole",)),
    ("tlacoyo", 1.35, ("tlacoyo", "tlacoyos")),
    ("molote", 1.35, ("molote", "molotes")),
    ("picadita", 1.35, ("picadita", "picaditas")),
    ("sope", 1.35, ("sope", "sopes")),
    ("huarache", 1.35, ("huarache", "huaraches")),
    ("gordita", 1.35, ("gordita", "gorditas")),
    ("chalupa", 1.35, ("chalupa", "chalupas")),
    ("memela", 1.35, ("memela", "memelas")),
    ("burrito", 1.3, ("burrito", "burritos")),
    ("fajitas", 1.3, ("fajita", "fajitas")),
    ("nachos", 1.3, ("nacho", "nachos")),
    ("tostada", 1.2, ("tostada", "tostadas", "toast", "toasts", "tostado")),
    ("tortilla", 1.15, ("tortilla", "tortillas")),
    ("ensalada", 1.2, ("ensalada", "ensaladas", "salad", "salads")),
    ("cesar", 1.2, ("cesar", "caesar")),
    ("sopa", 1.2, ("sopa", "sopas", "soup", "soups", "caldo", "caldos", "broth", "consome")),
    ("crema_sopa", 1.15, ("bisque", "chowder")),
    ("hamburguesa", 1.25, ("hamburguesa", "hamburguesas", "burger", "burgers", "cheeseburger")),
    ("sandwich", 1.25, ("sandwich", "sandwiches", "emparedado", "baguette", "panini", "club sandwich", "torta", "tortas")),
    ("club", 1.15, ("club",)),
    ("pizza", 1.25, ("pizza", "pizzas")),
    ("pasta", 1.2, ("pasta", "pastas", "spaghetti", "espagueti", "fetuccini", "fettuccine", "penne", "linguine", "tagliatelle", "macaroni")),
    ("lasagna", 1.25, ("lasagna", "lasana")),
    ("ravioli", 1.25, ("ravioli", "ravioles")),
    ("risotto", 1.25, ("risotto",)),
    ("carpaccio", 1.3, ("carpaccio",)),
    ("quiche", 1.3, ("quiche",)),

    # --- Panadería, frutas y postres ---
    ("pan", 1.15, ("pan", "panes", "bread", "bolillo", "telera", "roll", "rolls", "bun")),
    ("pan_dulce", 1.2, ("pan dulce", "sweet bread", "pastry", "pastries", "danish", "concha", "conchas", "cuernito")),
    ("croissant", 1.25, ("croissant", "croissants")),
    ("muffin", 1.25, ("muffin", "muffins", "panque", "cupcake")),
    ("bagel", 1.25, ("bagel", "bagels")),
    ("pastel", 1.2, ("pastel", "pasteles", "tarta", "cake", "cakes", "pie", "pay")),
    ("cheesecake", 1.25, ("cheesecake", "pay de queso", "pastel de queso")),
    ("brownie", 1.25, ("brownie", "brownies")),
    ("tiramisu", 1.3, ("tiramisu",)),
    ("flan", 1.25, ("flan", "crème caramel", "creme caramel", "custard")),
    ("helado", 1.2, ("helado", "helados", "nieve", "ice cream", "gelato", "sorbet", "sorbete")),
    ("galleta", 1.15, ("galleta", "galletas", "cookie", "cookies", "biscuit")),
    ("churro", 1.3, ("churro", "churros")),
    ("chocolate", 1.2, ("chocolate", "cacao", "cocoa")),
    ("vainilla", 1.15, ("vainilla", "vanilla")),
    ("caramelo", 1.15, ("caramelo", "caramel", "cajeta", "dulce de leche")),
    ("miel", 1.15, ("miel", "honey", "maple", "jarabe")),
    ("mermelada", 1.15, ("mermelada", "jam", "jelly", "compota", "marmalade")),
    ("fruta", 1.15, ("fruta", "frutas", "frutal", "fruit", "fruits")),
    ("naranja", 1.2, ("naranja", "naranjas", "orange", "oranges")),
    ("toronja", 1.2, ("toronja", "grapefruit")),
    ("mandarina", 1.2, ("mandarina", "tangerine", "mandarin")),
    ("limon", 1.2, ("limon", "limones", "lima", "lemon", "lime", "lemonade", "limonada")),
    ("fresa", 1.2, ("fresa", "fresas", "strawberry", "strawberries")),
    ("frutos_rojos", 1.2, ("frutos rojos", "moras", "berry", "berries", "mixed berries", "blueberry", "blueberries", "raspberry", "raspberries", "blackberry", "frambuesa", "zarzamora", "arandano")),
    ("manzana", 1.2, ("manzana", "manzanas", "apple", "apples")),
    ("platano", 1.2, ("platano", "platanos", "banana", "bananas", "plantain")),
    ("mango", 1.2, ("mango", "mangos", "mangoes")),
    ("pina", 1.2, ("pina", "pineapple")),
    ("papaya", 1.2, ("papaya",)),
    ("melon", 1.2, ("melon", "cantaloupe", "honeydew")),
    ("sandia", 1.2, ("sandia", "watermelon")),
    ("uva", 1.2, ("uva", "uvas", "grape", "grapes")),
    ("durazno", 1.2, ("durazno", "melocoton", "peach", "peaches")),
    ("pera", 1.2, ("pera", "peras", "pear", "pears")),
    ("coco", 1.2, ("coco", "coconut")),
    ("maracuya", 1.2, ("maracuya", "passion fruit")),
    ("guayaba", 1.2, ("guayaba", "guava")),
    ("higo", 1.2, ("higo", "higos", "fig", "figs")),
    ("nuez", 1.15, ("nuez", "nueces", "walnut", "walnuts", "pecan", "pecans", "nut", "nuts")),
    ("almendra", 1.15, ("almendra", "almendras", "almond", "almonds")),
    ("cacahuate", 1.15, ("cacahuate", "cacahuates", "mani", "peanut", "peanuts")),
    ("canela", 1.15, ("canela", "cinnamon")),

    # --- Bebidas y bar ---
    ("jugo", 1.2, ("jugo", "jugos", "zumo", "juice", "juices")),
    ("agua", 1.15, ("agua", "aguas", "water", "waters")),
    ("mineral", 1.1, ("mineral", "sparkling", "gasificada", "carbonated", "perrier", "tehuacan")),
    ("horchata", 1.3, ("horchata", "rice water")),
    ("jamaica", 1.3, ("jamaica", "hibiscus")),
    ("tamarindo", 1.3, ("tamarindo", "tamarind")),
    ("cafe", 1.2, ("cafe", "coffee", "cafeteria")),
    ("olla", 1.15, ("olla", "cafe de olla", "spiced coffee", "mexican spiced coffee")),
    ("descafeinado", 1.1, ("descafeinado", "decaf", "decaffeinated")),
    ("te", 1.2, ("te", "tea", "infusion", "herbal tea")),
    ("manzanilla", 1.2, ("manzanilla", "chamomile")),
    ("hierbabuena", 1.2, ("hierbabuena", "menta", "mint", "spearmint", "peppermint")),
    ("malteada", 1.2, ("malteada", "malteadas", "milkshake", "shake", "licuado", "smoothie")),
    ("refresco", 1.2, ("refresco", "refrescos", "soda", "soft drink", "soft drinks", "cola")),
    ("cerveza", 1.2, ("cerveza", "cervezas", "beer", "beers", "lager", "ale", "draft")),
    ("vino", 1.2, ("vino", "vinos", "wine", "wines")),
    ("tinto", 1.1, ("tinto", "red wine")),
    ("blanco", 1.1, ("blanco", "blanca", "blancos", "blancas", "white")),
    ("rosado", 1.1, ("rosado", "rose")),
    ("espumoso", 1.1, ("espumoso", "champagne", "prosecco", "cava")),
    ("tequila", 1.3, ("tequila",)),
    ("mezcal", 1.3, ("mezcal",)),
    ("margarita", 1.3, ("margarita", "margaritas")),
    ("ron", 1.2, ("ron", "rum")),
    ("vodka", 1.2, ("vodka",)),
    ("ginebra", 1.2, ("ginebra", "gin")),
    ("whisky", 1.2, ("whisky", "whiskey", "bourbon", "scotch")),
    ("coctel", 1.15, ("coctel", "cocteles", "cocktail", "cocktails")),

    # --- Colores, salsas, cocción y adjetivos culinarios ---
    ("verde", 1.1, ("verde", "verdes", "green", "salsa verde", "green sauce", "tomatillo")),
    ("rojo", 1.1, ("rojo", "rojos", "roja", "rojas", "red", "salsa roja", "red sauce")),
    ("negro", 1.1, ("negro", "negros", "negra", "negras", "black")),
    ("dorado", 1.05, ("dorado", "dorados", "dorada", "doradas", "golden", "crispy", "crujiente", "crunchy")),
    ("frito", 1.05, ("frito", "fritos", "frita", "fritas", "fried", "deep fried")),
    ("asado", 1.05, ("asado", "asados", "asada", "asadas", "parrilla", "grilled", "roast", "roasted", "broiled", "charbroiled")),
    ("horneado", 1.05, ("horneado", "horneados", "horneada", "horneadas", "horno", "baked")),
    ("empanizado", 1.05, ("empanizado", "empanizados", "empanizada", "empanizadas", "breaded", "crusted", "battered")),
    ("ahumado", 1.05, ("ahumado", "ahumados", "ahumada", "ahumadas", "smoked")),
    ("relleno", 1.05, ("relleno", "rellenos", "rellena", "rellenas", "stuffed", "filled")),
    ("deshebrado", 1.05, ("deshebrado", "deshebrada", "shredded", "pulled")),
    ("picante", 1.0, ("picante", "picantes", "spicy", "picoso", "picosa")),
    ("dulce", 1.0, ("dulce", "dulces", "sweet")),
    ("salado", 1.0, ("salado", "salados", "salada", "saladas", "salty", "savory")),
    ("natural", 0.75, ("natural", "naturales", "fresco", "frescos", "fresca", "frescas", "fresh", "freshly", "recien exprimido", "squeezed")),
    ("casero", 0.75, ("casero", "caseros", "casera", "caseras", "casa", "homemade", "house", "artesanal", "artisan")),
    ("especial", 0.75, ("especial", "especiales", "special", "signature", "chef", "supremo", "supreme")),
    ("tradicional", 0.75, ("tradicional", "tradicionales", "clasico", "clasica", "traditional", "classic")),
    ("mexicano", 0.85, ("mexicano", "mexicanos", "mexicana", "mexicanas", "mexican")),
    ("campesino", 0.9, ("campesino", "campesina", "campestre", "country", "farmhouse")),
    ("norteno", 0.95, ("norteno", "nortena", "northern")),
    ("oaxaqueno", 0.95, ("oaxaqueno", "oaxaquena", "oaxacan")),
    ("yucateco", 0.95, ("yucateco", "yucateca", "yucatan")),
    ("veracruzano", 0.95, ("veracruzano", "veracruzana", "veracruz")),
    ("salsa", 0.85, ("salsa", "salsas", "sauce", "gravy", "aderezo", "dressing")),
    ("caliente", 0.85, ("caliente", "calientes", "hot", "warm")),
    ("frio", 0.85, ("frio", "frios", "fria", "frias", "helado", "cold", "iced", "chilled")),

    # --- Tamaños, porciones y tiempos de menú ---
    ("sencillo", 0.85, ("sencillo", "sencilla", "single", "individual", "ind")),
    ("doble", 0.95, ("doble", "dobles", "double")),
    ("triple", 0.95, ("triple",)),
    ("chico", 0.85, ("chico", "chica", "pequeno", "pequena", "small", "petite", "jr", "junior")),
    ("mediano", 0.85, ("mediano", "mediana", "medium", "regular")),
    ("grande", 0.85, ("grande", "grandes", "large", "big", "jumbo", "familiar")),
    ("paquete", 0.9, ("paquete", "paq", "combo", "set", "meal")),
    ("copa", 0.9, ("copa", "glass", "cup", "taza")),
    ("botella", 0.9, ("botella", "bottle", "jarra", "pitcher", "carafe")),
    ("orden", 0.7, ("orden", "porcion", "order", "portion", "plato", "plate")),
    ("desayuno", 0.9, ("desayuno", "desayunos", "breakfast", "brunch")),
    ("comida", 0.9, ("comida", "comidas", "almuerzo", "lunch", "entree", "main course")),
    ("cena", 0.9, ("cena", "cenas", "dinner", "supper")),
    ("bebida", 0.9, ("bebida", "bebidas", "drink", "drinks", "beverage", "beverages")),
    ("postre", 0.9, ("postre", "postres", "dessert", "desserts")),
    ("entrada", 0.9, ("entrada", "entradas", "botana", "botanas", "appetizer", "appetizers", "starter", "starters")),
    ("guarnicion", 0.85, ("guarnicion", "guarniciones", "acompanamiento", "side dish", "sides")),
    ("infantil", 0.9, ("infantil", "nino", "ninos", "kids", "kid", "children")),
)


def _strip_accents(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", str(text or ""))
        if not unicodedata.combining(c)
    )


def _normalize_raw(text: str) -> str:
    s = _strip_accents(text).lower()
    s = _PAREN_RE.sub(" ", s)
    s = _NON_ALNUM_RE.sub(" ", s)
    return " ".join(s.split())


def _build_indexes():
    token_to_concept: dict[str, str] = {}
    phrase_to_concept: list[tuple[str, str]] = []
    concept_weights: dict[str, float] = {}
    invariant_concepts: set[str] = set()

    for inv in INVARIANT_CULINARY_TERMS:
        norm_inv = _normalize_raw(inv)
        if not norm_inv:
            continue
        cid = f"concept_{norm_inv.replace(' ', '_')}"
        concept_weights[cid] = 1.35
        invariant_concepts.add(cid)
        if " " in norm_inv:
            phrase_to_concept.append((norm_inv, cid))
        else:
            token_to_concept[norm_inv] = cid

    for cid_base, weight, terms in _CONCEPT_GROUPS:
        cid = f"concept_{cid_base}"
        concept_weights[cid] = max(concept_weights.get(cid, 0.0), weight)
        for raw_term in terms:
            norm_term = _normalize_raw(raw_term)
            if not norm_term:
                continue
            if norm_term in INVARIANT_CULINARY_TERMS:
                invariant_concepts.add(cid)
            if " " in norm_term:
                phrase_to_concept.append((norm_term, cid))
            else:
                token_to_concept[norm_term] = cid

    # Ordenar frases multi-palabra de más larga a más corta para reemplazo voraz
    phrase_to_concept.sort(key=lambda item: (-len(item[0].split()), -len(item[0])))
    return token_to_concept, phrase_to_concept, concept_weights, invariant_concepts


_TOKEN_TO_CONCEPT, _PHRASE_TO_CONCEPT, _CONCEPT_WEIGHTS, _INVARIANT_CONCEPTS = _build_indexes()

# Diccionario público exportado ES <-> EN (~180+ entradas)
BILINGUAL_GLOSSARY: dict[str, str] = dict(_TOKEN_TO_CONCEPT)
for _phrase, _cid in _PHRASE_TO_CONCEPT:
    BILINGUAL_GLOSSARY[_phrase] = _cid


def _stem_candidates(word: str) -> list[str]:
    """Genera variantes morfológicas ES/EN (singular, masculino) para búsqueda."""
    cands = [word]
    if len(word) > 4 and word.endswith("ies"):
        cands.append(word[:-3] + "y")
    if len(word) > 3 and word.endswith("es"):
        cands.append(word[:-2])
        cands.append(word[:-1])
    elif len(word) > 3 and word.endswith("s"):
        cands.append(word[:-1])
    for base in list(cands):
        if len(base) > 3 and base.endswith("a"):
            cands.append(base[:-1] + "o")
    return cands


def extract_bilingual_concepts(name: str) -> tuple[dict[str, float], list[str], set[str]]:
    """Convierte un nombre de platillo en ``(concept_weights, raw_unmapped, invariant_hits)``."""
    norm = _normalize_raw(name)
    if not norm:
        return {}, [], set()

    concepts: dict[str, float] = {}
    invariant_hits: set[str] = set()

    padded = f" {norm} "
    for phrase, cid in _PHRASE_TO_CONCEPT:
        needle = f" {phrase} "
        if needle in padded:
            w = _CONCEPT_WEIGHTS.get(cid, 1.15)
            concepts[cid] = max(concepts.get(cid, 0.0), w)
            if cid in _INVARIANT_CONCEPTS:
                invariant_hits.add(cid)
            padded = padded.replace(needle, " ")

    unmapped: list[str] = []
    for tok in padded.split():
        if not tok or tok in _STOPWORDS:
            continue
        matched_cid = None
        for cand in _stem_candidates(tok):
            if cand in _TOKEN_TO_CONCEPT:
                matched_cid = _TOKEN_TO_CONCEPT[cand]
                break
        if matched_cid is not None:
            w = _CONCEPT_WEIGHTS.get(matched_cid, 1.0)
            concepts[matched_cid] = max(concepts.get(matched_cid, 0.0), w)
            if matched_cid in _INVARIANT_CONCEPTS or tok in INVARIANT_CULINARY_TERMS:
                invariant_hits.add(matched_cid)
        else:
            stem = _stem_candidates(tok)[-1]
            cid = f"raw_{stem}"
            concepts[cid] = max(concepts.get(cid, 0.0), 1.0)
            unmapped.append(stem)

    return concepts, unmapped, invariant_hits


def bilingual_similarity(name_a: str, name_b: str) -> float:
    """Similitud semántica bilingüe ES <-> EN en rango ``[0.0, 1.0]``.

    Combina normalización a conceptos canónicos bilingües, Jaccard ponderado,
    similitud difusa para cognados no mapeados y bonus por nombres propios
    culinarios invariantes (p. ej. ``chilaquiles``, ``enchiladas``, ``tacos``).
    """
    norm_a = _normalize_raw(name_a)
    norm_b = _normalize_raw(name_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0

    concepts_a, unmapped_a, inv_a = extract_bilingual_concepts(name_a)
    concepts_b, unmapped_b, inv_b = extract_bilingual_concepts(name_b)
    if not concepts_a or not concepts_b:
        return 0.0

    all_keys = set(concepts_a) | set(concepts_b)
    shared_keys = set(concepts_a) & set(concepts_b)

    inter_weight = sum(min(concepts_a[k], concepts_b[k]) for k in shared_keys)
    union_weight = sum(max(concepts_a.get(k, 0.0), concepts_b.get(k, 0.0)) for k in all_keys)

    # Cognados/typos entre tokens crudos que no estuvieron en el glosario
    rem_a = [u for u in unmapped_a if f"raw_{u}" not in shared_keys]
    rem_b = [u for u in unmapped_b if f"raw_{u}" not in shared_keys]
    used_b: set[int] = set()
    for ua in rem_a:
        best_j, best_r = None, 0.0
        for j, ub in enumerate(rem_b):
            if j in used_b:
                continue
            r = SequenceMatcher(None, ua, ub).ratio()
            if r >= 0.80 and r > best_r:
                best_j, best_r = j, r
        if best_j is not None:
            used_b.add(best_j)
            inter_weight += best_r
            union_weight = max(inter_weight, union_weight - 1.0)

    if union_weight <= 0.0 or inter_weight <= 0.0:
        return 0.0

    jaccard = inter_weight / union_weight

    # Bonus por cobertura cuando uno de los nombres incluye todos los conceptos núcleo del otro
    min_weight = min(sum(concepts_a.values()), sum(concepts_b.values()))
    containment = (inter_weight / min_weight) if min_weight > 0 else 0.0
    score = 0.75 * jaccard + 0.25 * containment

    # Bonus por nombres propios invariantes compartidos (chilaquiles, tacos, mole, etc.)
    shared_invariants = inv_a & inv_b
    if shared_invariants and len(shared_keys) >= 2:
        score += 0.12 * len(shared_invariants)
    elif shared_invariants:
        score += 0.06 * len(shared_invariants)

    return round(min(1.0, max(0.0, score)), 4)
