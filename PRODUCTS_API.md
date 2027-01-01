# Produkty przez API (fork)

Wszystko, co robi strona **Produkty**, da się zrobić przez API: założyć produkt z częściami,
podpiąć płyty (także hurtem z folderu), dać zdjęcie, składać zamówienia i poprawiać stan.
Logika jest w `backend/app/services/products.py` i `product_planner.py`, trasy w
`backend/app/api/routes/products.py`.

## Dostęp

- Klucz API: Ustawienia → Klucze API. Wystarczą domyślne uprawnienia **Dodawanie do kolejki**
  (`can_queue`, zmiany) i **Odczyt statusu** (`can_read_status`, odczyt i pliki biblioteki).
  Klucz działa w ramach uprawnień swojego właściciela.
- Nagłówek: `X-API-Key: <klucz>`. Bez włączonego logowania klucz nie jest potrzebny.
- Adres: `http://<bambuddy>:8000/api/v1/products`.

W przykładach:

```bash
export BB=http://bambuddy.local:8000/api/v1
export KEY=bb_xxxxxxxx
```

## Produkt z częściami i płytami w jednym kroku

Części mają nazwę, liczbę sztuk na produkt (`quantity`), `matched` (ta sama drukarka dla jednego
produktu, np. góra i dół) i `finish_minutes` (praca po wydruku przed gotowym produktem, np. 60 przy
dole i trayu, gdy tray wkleja się do dołu i schnie godzinę; planer drukuje te części wcześniej).
Płyta to pocięty plik z biblioteki (`library_file_id`, model drukarki bierze z pliku) i sztuki
części, które drukuje. Część wskazuje się nazwą (`part_name`, wielkość liter bez znaczenia) albo
indeksem w `parts` (`part`).

```bash
curl -s -X POST "$BB/products/" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{
  "name": "Pudełko 9mm",
  "parts": [
    {"name": "Góra", "quantity": 1, "matched": true},
    {"name": "Dół", "quantity": 1, "matched": true, "finish_minutes": 60},
    {"name": "Tray", "quantity": 1, "finish_minutes": 60}
  ],
  "plates": [
    {"library_file_id": 101, "pieces": [{"part_name": "Góra", "pieces": 2}]},
    {"library_file_id": 102, "pieces": [{"part_name": "Dół", "pieces": 2}]},
    {"library_file_id": 140, "pieces": [{"part_name": "Góra", "pieces": 1}, {"part_name": "Dół", "pieces": 1}]}
  ]
}'
```

Odpowiedź to cały produkt (`id`, `parts` z identyfikatorami, `plates`, stan, zamówienia).
`PUT /products/{id}` z tym samym kształtem zastępuje produkt w całości: części z `id` zostają (ze
swoim stanem), płyty z tym samym plikiem zachowują swój wiersz (i czekające zadania planera).

## Płyty hurtem z folderu

`POST /products/{id}/plates/suggest` przegląda pocięte pliki w folderze (z podfolderami, chyba że
`"recursive": false`) albo z listy `library_file_ids` i zgaduje z nazwy pliku i nazwy druku, które
części drukują:

- część pasuje, gdy jej nazwa albo słowo z `keywords` jest słowem w nazwie (bez polskich znaków,
  `Góra` pasuje do `9mm_gora_x2`);
- sztuki: liczba obiektów na płycie z 3MF, inaczej liczba z nazwy (`x3`, `3szt`, `3pcs`), inaczej 1;
- plik z kilkoma częściami dzieli obiekty po równo (np. `22lr_gora_dol_tray`, 3 obiekty → po 1).

Bez `apply` tylko pokazuje propozycje (każdy pocięty plik z modelem, także te bez dopasowania, z
pustym `pieces`), więc służy też do listowania folderu. Z `"apply": true` dodaje te z dopasowaniem,
pomijając pliki, które produkt już ma.

```bash
curl -s -X POST "$BB/products/7/plates/suggest" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{
  "folder_id": 12,
  "keywords": {"Góra": ["top", "lid", "wieczko"], "Dół": ["bottom", "base"]}
}' | jq '.suggestions[] | {file: .file.filename, model: .file.model, pieces, found_by}'

curl -s -X POST "$BB/products/7/plates/suggest" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"folder_id": 12, "keywords": {"Góra": ["top"]}, "apply": true}' | jq .applied
```

Pojedyncze płyty:

```bash
# dodaj albo zmień sztuki (ten sam plik dostaje nowe sztuki zamiast drugiej płyty)
curl -s -X POST "$BB/products/7/plates" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"plates": [{"library_file_id": 155, "pieces": [{"part_name": "Tray", "pieces": 6}]}]}'

# usuń płytę (id z "plates" w odpowiedzi produktu, nie id pliku)
curl -s -X DELETE "$BB/products/7/plates/33" -H "X-API-Key: $KEY"
```

Plik musi mówić, dla jakiej drukarki jest pocięty (`sliced_for_model`, albo drukarka ustawiona dla
pliku w Menedżerze plików); inaczej API odpowiada 400. Dodanie płyt nie przelicza planu: gdy
otwarte zamówienia mają z nich korzystać, wywołaj `POST /products/{id}/replan`.

Co wie biblioteka o pliku (model, czas, gramy, liczba obiektów): `GET /products/file-info/{library_file_id}`.

### Płyta mieszana: kilka produktów na jednej płycie

Płyta może drukować też części innych produktów, np. 2 uchwyty pojedyncze, 2 podwójne, 1 potrójny,
1 poczwórny i uchwyt na broń, a każdy z nich to osobny produkt z własnym SKU i zamówieniami. Taka
płyta jest **wspólna**: to jeden wiersz, widoczny przy każdym z tych produktów. Jeden wydruk liczy
się dla wszystkich (stan, zamówienia, kontrola jakości), a produkty połączone wspólnymi płytami
(„rodzina”) są planowane razem jednym planem. Planer sam wybiera, kiedy opłaca się mix, a kiedy
płyty dedykowane. Produkt bez wspólnych płyt planuje się tak jak wcześniej.

Części innych produktów podaje się po `part_id`:

```bash
# PUT/POST produktu: "others" to dokładnie te sztuki innych produktów; pominięte (null) zostawia,
# co płyta już ma, więc klient, który nie zna płyt mieszanych, ich nie kasuje
curl -s -X PUT "$BB/products/21" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{
  "name": "Uchwyt pojedynczy",
  "parts": [{"id": 51, "name": "Uchwyt"}],
  "plates": [{"library_file_id": 300, "pieces": [{"part": 0, "pieces": 2}],
              "others": [{"part_id": 52, "pieces": 2}, {"part_id": 53, "pieces": 1}]}]
}'

# POST /plates: część innego produktu po part_id; płyta tego pliku, na której tamten produkt już
# jest, staje się wspólna zamiast drugiej kopii; wymienione sztuki są ustawiane, reszta zostaje
curl -s -X POST "$BB/products/21/plates" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"plates": [{"library_file_id": 300, "pieces": [{"part_name": "Uchwyt", "pieces": 2}, {"part_id": 52, "pieces": 2}]}]}'
```

Dołączenie do istniejącej płyty mieszanej (także w `PUT`) dopisuje produkt i nie usuwa tego, co
płyta już drukuje. Ten sam plik w dwóch produktach bez `others` zostaje dwiema osobnymi płytami
(np. plik traya pasujący do pudełka /100 i /50 drukuje tray dla jednego z nich naraz).

W odpowiedzi `plates[].pieces` to części tego produktu, `plates[].others` to części innych
produktów (`part_id`, `pieces`, `product_id`, `product_name`, `part_name`), a `holder_product_id`
pokazuje produkt trzymający płytę, gdy to inny produkt. Płyta pominięta w `PUT` albo usunięta
przez `DELETE /products/{id}/plates/{plate_id}` traci tylko sztuki tego produktu i zostaje u pozostałych.
Usunięcie produktu przekazuje jego wspólne płyty i zadania innemu produktowi z płyty, więc ich stan
zostaje. Produkty z częściami dopasowanymi (`matched`) nie mogą dzielić płyty (400).

## Zdjęcie produktu

Bez własnego zdjęcia produkt pokazuje miniaturę pierwszej płyty.

```bash
# wgraj (PNG/JPEG/WebP…, zapisywane jako PNG do 512 px)
curl -s -X POST "$BB/products/7/thumbnail" -H "X-API-Key: $KEY" -F "file=@pudelko-9mm.jpg"

# albo weź miniaturę dowolnego pliku z biblioteki (np. zdjęcia wgranego do Menedżera plików)
curl -s -X POST "$BB/products/7/thumbnail/from-file/210" -H "X-API-Key: $KEY"

# podgląd i usunięcie własnego zdjęcia
curl -s "$BB/products/7/thumbnail" -H "X-API-Key: $KEY" -o podglad.png
curl -s -X DELETE "$BB/products/7/thumbnail" -H "X-API-Key: $KEY"
```

## Zamówienia i plan

```bash
# zamówienie (termin opcjonalny, UTC); od razu przelicza plan wszystkich otwartych zamówień
curl -s -X POST "$BB/products/7/orders" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"quantity": 3, "due_date": "2026-11-30T15:00:00Z", "notes": "sklep #1234",
       "external_source": "shop", "external_ref": "1234"}'

curl -s -X PATCH "$BB/products/orders/15" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{"quantity": 4}'
curl -s -X POST "$BB/products/orders/15/cancel" -H "X-API-Key: $KEY"
curl -s -X POST "$BB/products/7/replan" -H "X-API-Key: $KEY"
# cała kolejka: plan wszystkich produktów z otwartymi zamówieniami, najpilniejsze pierwsze
# -> {"products", "created", "kept", "replaced", "held", "failed": [id produktu, ...]}
curl -s -X POST "$BB/products/replan" -H "X-API-Key: $KEY"
curl -s "$BB/products/7" -H "X-API-Key: $KEY"   # stan, zamówienia z postępem i prognozą, zadania

# zamówienia ręczne (nie z Base) wszystkich produktów, jak zakładka „Ręczne” na stronie Zamówienia:
# otwarte w kolejności, w jakiej dzielą stan (najbliższy termin pierwszy), z "label" (tak podpisuje
# je kolejka: notatka albo "#15"), postępem części, prognozą, liczbą płyt w kolejce ("plates") i
# drukarkami, które drukują coś dla nich teraz ("printing_on"); closed: ostatnie 50 zrobionych i anulowanych
curl -s "$BB/products/orders" -H "X-API-Key: $KEY"
curl -s "$BB/products/orders?state=closed" -H "X-API-Key: $KEY"
# płyty, które plan drukuje dla zamówienia ręcznego (jak /base-sync/orders/{id}/plates dla Base)
curl -s "$BB/products/orders/15/plates" -H "X-API-Key: $KEY"
# co to zamówienie zabrało innym otwartym zamówieniom (bez tego nie zdążyłoby na termin albo ma
# priorytet) i płyty, które drukują się teraz dla nich (jak /base-sync/orders/{id}/taken dla Base):
# [{"product_order_id", "label", "title", "parts": [{"part_id", "name", "pieces"}], "plates": [...]}]
curl -s "$BB/products/orders/15/taken" -H "X-API-Key: $KEY"
# priorytet (też "priority": true przy tworzeniu): płyty na początek kolejki druku, przelicza plan;
# zamówienie z Base: PUT /base-sync/orders/{order_id}/priority (tu 409)
curl -s -X PUT "$BB/products/orders/15/priority" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"priority": true}'
```

Zamówienie z `priority` (zamówienie ręczne i z Base, `PUT .../priority`) idzie przed każde inne bez
względu na termin: bierze pierwsze części ze stanu, jego produkt planuje się pierwszy, a jego płyty
stają w kolejce przed czekającymi zadaniami planera innych zamówień (kilka priorytetowych: najbliższy
termin, potem najstarsze). Trwający wydruk się nie przerywa, zadania dodane lub przeniesione ręcznie
zostają na miejscach; zdjęty priorytet oddaje płytom miejsca według terminu. Lista `GET /products/orders`
i lista zamówień z Base mają priorytetowe na początku (`priority: true`), a `GET /products/order-tags`
ma `priority` przy zamówieniu.

Para `external_source` + `external_ref` jest unikalna: ponowione utworzenie tego samego zamówienia ze
sklepu dostaje 409 zamiast drugiego zamówienia. Odpowiedź planu: `planned_jobs` (płyty w kolejce dla
planu), `created` (nowe zadania), `kept` (czekające zadania zostawione, z ręcznymi zmianami w
kolejce i na swoim miejscu; czas druku dostają z planu), `held` (zadania dodane albo przesunięte ręcznie, zostawione
tak, jak są), `replaced` (usunięte), `ready_at`, `finish_at`, `short` (części, dla których żadna
drukarka nie ma płyty). Nowe zadania wchodzą przed pierwsze czekające zadanie innego produktu z
późniejszym terminem, inaczej na koniec. Każde przeliczenie (zamówienie, `replan`, korekta,
anulowanie w kolejce) planuje też od nowa produkty mniej pilne za tym produktem, najpilniejszy
pierwszy; odpowiedź mówi o tym produkcie. Płyta planuje się na czas z historii wydruków (mediana
ostatnich udanych tego samego cięcia, gdy są co najmniej 3) i z ryzykiem nieudanego wydruku;
zadanie w kolejce ma ten czas w `print_time_seconds`. Zadania w kolejce czekające na filament
zajmują w planie pas od chwili, gdy ktoś będzie na miejscu, plus `filament_swap_minutes`. Zadanie w kolejce z plikiem i płytą, które są płytą
dokładnie jednego produktu, jest do niego dołączane (`by_hand` w `jobs` produktu). Jego części idą
na stan i do zamówień tylko przy włączonym `hand_prints_count` w ustawieniach (domyślnie wyłączone);
inaczej `counted: false`: zadanie widać i można je sprawdzić, ale zamówienia drukują się w całości,
jakby go nie było. `moved` oznacza zadanie planera przesunięte ręcznie na inną drukarkę.

Zadanie w `jobs` produktu ma `print_time_seconds` (szacunek slicera), `planned_seconds` (czas, którego
użył plan, czyli czas zadania w kolejce) i `learned` (`true`, gdy ten czas pochodzi z historii
wydruków i różni się od szacunku). Otwarte zamówienie bez prognozy (`estimated_ready_at: null`) ma
`no_estimate_reason`: `no_printer` (czekająca płyta, której prognoza nie stawia na żadnej drukarce),
`held` (czekająca płyta wstrzymana z innego powodu: powód oczekiwania, jeszcze nie ruszyła, brak
modelu) albo `nothing_queued` (nic czekającego ani drukowanego go nie obsługuje albo wszystko jest
rozstawione, a części dalej brakuje); z prognozą `null`. Zamówienie z Base ma `base_order_id` i
idzie za zamówieniem w Base: `PATCH` z inną `quantity` i `cancel` odpowiadają 409 („This order comes
from Base: change it on the Orders page”), bo kolejny odczyt by to cofnął; `due_date` i `notes`
można zmienić.

Odpowiedzi, po których plan liczy się od nowa (zamówienie, `PATCH`, `cancel`, `replan` jednego
produktu, korekta i przeniesienie stanu, preferencja płyty, anulowanie w kolejce, kontrola jakości,
`accept` / `reset` / `skip` / `requeue` w Base; nie `POST /products/replan` całej kolejki), mają
też `also_replanned` (produkty mniej pilne, przeliczone w tym samym przebiegu, których plan zmienił
kolejkę: `product_id`, `name`, `created`, `replaced`) i `plan_failed` (`product_id`, `name`:
przeliczone w tym przebiegu, plan się nie udał, zostały jak były). Po zatwierdzeniu przebiegu
backend wysyła do wszystkich klientów komunikat WebSocket
`{"type": "products_replanned", "product_ids": [...]}` (każdy przeliczony produkt), także po
przebiegu z odczytu Base.

### Preferowana drukarka płyty

```bash
# preferuj drukarkę 3 dla czekającej płyty planera (zadanie produktu 42); null = „Automatycznie”
curl -s -X PUT "$BB/products/jobs/42/preference" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"printer_id": 3}'
# płyty, które plan drukuje dla zamówienia z Base: drukarka, start/koniec z prognozy, filament,
# drukarki do wyboru, preferencja i dlaczego płyta jest gdzie indziej
curl -s "$BB/base-sync/orders/900001/plates" -H "X-API-Key: $KEY"
```

Preferencja to szturchnięcie, nie przypięcie: po zapisie produkt jest planowany od nowa (odpowiedź
jak z `replan`), a płyta zostaje na preferowanej drukarce, chyba że inna skończy wcześniej o więcej
niż `max(prefer_margin_minutes, prefer_margin_pct % czasu druku płyty)` albo preferowana musiałaby
założyć lub wymienić szpulę, a inna nie. Płyta drukowana w miejsce tej zadania (ten sam plik albo
płyta tego modelu z tymi samymi częściami) przejmuje preferencję także przy kolejnych planach.
Tylko czekająca płyta planera (nie dodana ani przesunięta ręcznie, 409) i drukarka tego modelu co
plik płyty (400). W `plates`: `overruled` to `earlier` (`overruled_by_s` sekund wcześniej),
`filament`, `unavailable` albo `pieces` (reszta kompletu już z innej drukarki); `filament[]` ma
`type`, `color`, `grams`, `left` (ile zostanie na szpuli po płycie, `null` gdy nieznane) i `swap`
(`load` — trzeba założyć, `change` — szpula się skończy). Płyta ma też `planned_seconds` i `learned`
jak zadanie produktu.

### Przeniesienie płyty na inną drukarkę (także innego modelu)

```bash
# dokąd może iść czekająca płyta planera (zadanie kolejki 674): każda drukarka z płytami jej modelu,
# które wydrukują te same części, albo powodem odmowy
curl -s "$BB/products/queue-items/674/move-options" -H "X-API-Key: $KEY"
# przenieś ją (z czekającymi płytami jej kompletu z tej samej drukarki) na drukarkę 1
curl -s -X POST "$BB/products/queue-items/674/move" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"printer_id": 1}'
```

`move-options`: `movable` (`reason`: `not_planned` — nie czekająca płyta planera albo dodana
ręcznie, `being_sent`), `printer_id`/`printer_name` (gdzie jest teraz), `products`, `pieces`
(wszystko, co się przenosi), `jobs` (ta płyta, potem płyty kompletu, które idą z nią) i `targets[]`:
`allowed` albo `reason` (`current`, `disabled`, `no_model`, `no_plate`, `tags`, `guard` z `detail`
bramki modelu), `plates[]` (płyty modelu drukarki: plik, części, `duration_s`), `split` (więcej płyt
niż teraz), `surplus[]` (sztuki ponad potrzebę, idą na stan), `swap` (inne pliki niż teraz), `pairs`
(`here` — części parowane tworzą komplet na tej drukarce, `elsewhere` — sparują się z częścią z innej
drukarki) i `available`. `move` tworzy nowe zadania przypięte do drukarki w miejscu starych w kolejce
(stare znikają), liczone jako przesunięte ręcznie, potem planuje produkt od nowa; odpowiedź jak z
`replan` plus `moved` (nowe zadania kolejki) i `removed`. Drukarka, której nie ma w `allowed`: 400 i
nic się nie zmienia; płyta, która już ruszyła albo jest wysyłana: 409.

### Rozbicie płyty na mniejsze płyty

```bash
# jak można rozbić czekającą płytę planera (zadanie kolejki 321) na mniejsze płyty jej modelu
curl -s "$BB/products/queue-items/321/split-options" -H "X-API-Key: $KEY"
# rozbij ją jednym ze sposobów (plate_id z splits[].plates), każdą płytę na wybranej drukarce
curl -s -X POST "$BB/products/queue-items/321/split" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"plates": [{"plate_id": 12, "printer_id": 6}, {"plate_id": 15, "printer_id": 6}]}'
```

`split-options`: `splittable` (`reason`: `not_planned`, `being_sent`, `one_piece` — płyta drukuje jedną
sztukę, `no_smaller` — żadne mniejsze płyty jej modelu nie drukują tych części), `printer_id`/`printer_name`,
`model`, `filename`, `pieces`, `duration_s` (czas płyty teraz) i `splits[]`: sposoby na dwie płyty albo
więcej, z których żadnej nie da się pominąć (najpierw bez nadwyżki, potem najmniej płyt, potem najkrótsze);
każda płyta ma `printers` (drukarki tego samego modelu, które przepuszczą tagi i bramka modelu, domyślna
pierwsza — ta, na której płyta jest teraz), sposób ma `duration_s` i `surplus[]`. `sets` to części
parowane produktu (góra i dół z `per_unit`), żeby ostrzec przed rozdzieleniem kompletu między drukarki.
`split` przyjmuje płyty jednego ze sposobów, każdą z drukarką z jej `printers` (inaczej 400 i nic się nie
zmienia): nowe zadania przypięte do drukarek w miejscu starego w kolejce, z `split_by_hand` — kolejne plany
je zostawiają (bez tego planer znów wydrukowałby te części na jak najmniejszej liczbie płyt), a płyta na
innej drukarce niż planowa liczy się też jako przeniesiona. Odpowiedź jak z `replan` plus `split` (nowe
zadania) i `removed`. Na drukarkę innego modelu płytę po rozbiciu przenosi `move`. Zadania produktu i
płyty zamówienia mają `split: true`, a preferowanej drukarki się im nie ustawia (409).

`move-options`/`move` i `split-options`/`split` biorą też płytę produktu dodaną do kolejki ręcznie (plik
płyty z biblioteki albo historii): zadanie jeszcze niepowiązane z produktem jest wiązane przy tym
(`by_hand`). Nowe zadania zostają `by_hand` (plany ich nie ruszają, nawet bez zamówienia), przeniesienie
nie zabiera płyt planu (`move-options` ma wtedy `by_hand: true`). Zadanie z pliku, który nie jest płytą
żadnego produktu: 404.

### Przypisanie płyty do zamówienia

```bash
# do jakich zamówień można przypisać płytę w kolejce (zadanie 321) i dla jakich drukuje teraz
curl -s "$BB/products/queue-items/321/order-options" -H "X-API-Key: $KEY"
# przypisz ją do zamówienia produktu 15 (null: z powrotem automatycznie)
curl -s -X PUT "$BB/products/queue-items/321/order" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"order_id": 15}'
```

`order-options`: `assignable` (płyta czekająca albo drukowana; `reason: not_active`), `for_order_id`
(zamówienie przypisane ręcznie albo null), `by_hand` i `counted`, `orders[]` (otwarte zamówienia jej
produktów w kolejności, w jakiej dzielą stan: `product_order_id`, `label`, `title`, `product`,
`quantity`, `due`, `priority`) i `serving[]` (dla kogo drukuje teraz). `order` zapisuje
`ProductJob.for_order_id` i planuje produkt od nowa (odpowiedź jak z `replan`): sztuki płyty idą najpierw
do tego zamówienia, także po wydruku, reszta jak zwykle. Płyta dodana ręcznie liczy się, dopóki jest
przypisana. Zamówienie spoza otwartych zamówień jej produktów: 400; płyta wydrukowana albo usunięta: 409.
Zadania produktu i płyty zamówienia mają `for_order_id`.

### Druk na stan

Produkty do wydrukowania na zapas, zawsze za zamówieniami klientów. Nie są zamówieniami produktów:
plany i prognozy zamówień ich nie liczą, a gotowe sztuki trafiają na półkę (`stock[].shelf`).

```bash
# 150 sztuk produktu 4 i 50 produktu 7, drukowane w tej kolejności
curl -s -X POST "$BB/stock-orders" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"name": "Zima", "lines": [{"product_id": 4, "quantity": 150}, {"product_id": 7, "quantity": 50}]}'
# w toku (albo ?state=closed: ostatnie zakończone)
curl -s "$BB/stock-orders" -H "X-API-Key: $KEY"
# zmień nazwę i linie (cała lista od nowa) / nie drukuj więcej (wydrukowane zostaje na półce)
curl -s -X PUT "$BB/stock-orders/3" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"name": "Zima", "lines": [{"product_id": 4, "quantity": 100}]}'
curl -s -X POST "$BB/stock-orders/3/cancel" -H "X-API-Key: $KEY"
```

Odpowiedź: `status` (`open`, `done`, `cancelled`), `quantity` i `units_ready` razem, `printing_on` i `lines[]`:
`units_ready`, `parts[]` (`ready` z `needed`), `printing` i `waiting` (płyty teraz; w kolejce czeka po kilka na
drukarkę, następne dochodzą same), `blocked` (`no_plates`: część bez pociętej płyty, `failing`: płyty ciągle
się nie udają). Produkt bez płyt na wszystkie części albo podany dwa razy: 400/422. W `order-tags` takie
zadanie ma `for_stock`, `stock_order_id` i `stock_name`, w zadaniach produktu `stock_order_id`.
`POST /products/queue-items/{id}/cancel` przyjmuje dla niego tylko `{"then": "replan"}`.

### Wydruk zamówienia anulowany w kolejce

Zwykłe `POST /queue/{id}/cancel` na zadaniu planera zostawia zamówienia bez części i bez niczego w
kolejce, dopóki coś innego nie przeliczy planu. Zamiast tego:

```bash
# wydrukuj ponownie: zadanie anulowane, produkt planowany od nowa (wraca, może na innej drukarce/płycie)
curl -s -X POST "$BB/products/queue-items/321/cancel" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"then": "replan"}'
# mam te części: sztuki z zadania idą na stan (bez drukarki), potem plan
curl -s -X POST "$BB/products/queue-items/321/cancel" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"then": "stock"}'
# wycofaj zamówienia (id zamówień produktu z GET /products/order-tags); zamówienie z Base idzie w całości
curl -s -X POST "$BB/products/queue-items/321/cancel" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"then": "withdraw", "orders": [15]}'
```

Tylko czekające zadanie planera (inne: 409, bez `orders` przy `withdraw`: 400). Odpowiedź:
`replanned` (produkty), `created`, `kept`, `stocked`, `withdrawn` (zamówienia produktu),
`withdrawn_base_orders`, `short`, `also_replanned`, `plan_failed`. Wydruk zatrzymany w trakcie (Stop w kolejce albo przerwany na
drukarce) przelicza plan sam, jak nieudany.

## Stan części

```bash
# korekta: wyrzucona wadliwa sztuka (-1) albo znalezione sztuki (+n); printer_id opcjonalny
curl -s -X POST "$BB/products/7/stock" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"part_id": 21, "printer_id": 3, "delta": -1, "note": "pęknięta"}'

# przeniesienie: świadome złożenie góry z jednej drukarki z dołem z innej
curl -s -X POST "$BB/products/7/stock/move" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"part_id": 22, "from_printer_id": 2, "to_printer_id": 3, "pieces": 1}'
```

Obie operacje przeliczają plan. Korekta bez `printer_id` to sztuki bez drukarki: łączą się w komplet
z sztukami z dowolnej drukarki (np. luźna góra plus dół wydrukowany gdziekolwiek). Korekta trafia na
półkę (`stock[].shelf`): żadne zamówienie nie bierze jej samo, tylko gdy ktoś zaznaczy ją w zamówieniu
jako „mam” (`have`); ujemna zdejmuje najpierw z półki. Przeniesienie bierze najpierw sztuki, które
liczą zamówienia, potem z półki (półka idzie za nimi).

## Kontrola jakości

Zakończone zadania produktu czekają na sprawdzenie (do 7 dni) i do tego czasu ich sztuki liczą się jako
dobre. Strona pyta o to przy „Płyta zdjęta” (tylko o płytę, która leży na drukarce), karta drukarki
ma licznik „do sprawdzenia”, a zakładka „Do sprawdzenia” zbiera wszystko (także sprawdzone z 7 dni, do
poprawienia).

```bash
# do sprawdzenia (opcjonalnie tylko z jednej drukarki); tylko płyta na drukarce; sprawdzone z 7 dni
curl -s "$BB/products/qc?printer_id=3" -H "X-API-Key: $KEY"
curl -s "$BB/products/qc?printer_id=3&on_plate=true" -H "X-API-Key: $KEY"
curl -s "$BB/products/qc?checked=true" -H "X-API-Key: $KEY"

# wszystko dobre / 1 wadliwa góra (id części); ponowne sprawdzenie zastępuje poprzednie
curl -s -X POST "$BB/products/jobs/55/check" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{}'
curl -s -X POST "$BB/products/jobs/55/check" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"rejected": [{"part_id": 21, "pieces": 1}], "source": "plate_clear"}'

# płyta wydrukowana ręcznie: wadliwe wracają do druku tylko na życzenie, pierwsze w kolejce albo na końcu
curl -s -X POST "$BB/products/jobs/55/check" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"rejected": [{"part_id": 21, "pieces": 3}], "reprint": "asap"}'

# cofnięcie: zadanie znowu czeka na sprawdzenie
curl -s -X POST "$BB/products/jobs/55/uncheck" -H "X-API-Key: $KEY"
```

Wadliwe sztuki wypadają ze stanu i produkt jest planowany od nowa (`replanned: true`); zamówienie, które
zamknęło się z wadliwą sztuką, otwiera się znowu (`reopened_orders`). Sztuk, których żadne zamówienie
nie potrzebuje (płyta wydrukowana ręcznie, `by_hand: true` na liście), planer sam nie dodrukuje:
`reprint` (`"asap"` albo `"end"`) kolejkuje tę samą płytę jeszcze raz (tam, gdzie szła: ta drukarka albo
dowolna danego modelu, z tymi samymi slotami i opcjami; gdy tamtego zadania już nie ma w historii, na
drukarkę, która ją drukowała) i zwraca `reprint_item_id`. Lista mówi, jak idzie dodruk (`reprint`:
`waiting`, `printing`, `done`); póki czeka albo się drukuje, kolejny `reprint` jest pomijany. Cofnięcie
sprawdzenia albo poprawka na „wszystko dobre” zdejmuje z kolejki dodruk, który jeszcze nie ruszył. Odpowiedź trafia też jako werdykt
do archiwum wydruku (dobry, albo odrzucony, gdy wszystkie sztuki były wadliwe; `source` to skąd), więc
statystyki Dobry/Odrzucony ją widzą; upstreamowe pytanie o wynik jest dla zadań planera wyłączone.

## Zamówienia z Base (base.com)

Bambuddy może co kilka minut czytać zamówienia z wybranych statusów w Base (np. „Przyjęte do
realizacji” i statusy „DZIŚ / Jutro / Pojutrze / 3+ Dni”, do których automat przenosi je po kilku
sekundach) i zamieniać ich pozycje na zamówienia produktów. **Tylko czyta**: niczego w Base nie
zmienia. Z danych kupującego zapisuje tylko imię i nazwisko (`buyer_name`: odbiorca paczki, inaczej nazwa
z faktury albo firma), nagłówek zamówienia na liście, i login z platformy (nick z Allegro,
`buyer_login`), którym podpisuje wydruki; zostaje też numer zamówienia, źródło, status, data
potwierdzenia, termin wysyłki i pozycje (SKU, nazwa, ilość). Adresu, telefonu ani maila nie zapisuje. Logika: `backend/app/services/base_sync.py`, trasy `/base-sync`.

- **SKU** łączy pozycję z Base z produktem: w produkcie pole `skus` (`[{"sku": "SKU-BOX-100-B",
  "units": 1}]`, `units` to liczba produktów w jednej sprzedanej sztuce, np. 3 dla zestawu) albo
  `PUT /base-sync/skus/{sku}` z `{"product_id": 7, "units": 1}`. `{"product_id": null}` oznacza
  SKU, którego nie drukujemy (zaklejki, rzeczy kupowane): takie pozycje są pomijane bez pytania.
  Pozycje z SKU bez produktu czekają; `GET /base-sync/skus` zwraca mapowanie i listę `unmapped`.
- **Pozycja bez produktu** (zrobiona ręcznie, produktu jeszcze nie ma w Bambuddy) jest „mam”
  tak samo jak produkt: w `accept` i `draft` obok `products` idzie `lines`, np.
  `[{"key": "sku-insert-eva", "have": 1}]` (`key` z `lines[].key` zamówienia: SKU małymi
  literami, bez SKU `name:` i nazwa; `have` to sztuki, które już są). Dla nich nic się nie
  drukuje, także gdy produkt dopisze się później. Zamówienie w produkcji ma je w `lines[].have`,
  czekające w `draft.lines`; `reset` je zapomina, jak `held`. Pozycja bez produktu (niezmapowana,
  nie „nie drukujemy”) trzyma zamówienie w produkcji, dopóki nie ma się całej albo jej SKU nie
  zostanie zmapowane (na produkt albo „nie drukujemy”); cała „mam” znika też z listy `unmapped`.
- **Nowe zamówienie** czeka na zatwierdzenie (`POST /base-sync/orders/{order_id}/accept`, albo
  `/skip`), chyba że w ustawieniach jest `auto_accept`. Zatwierdzone zamówienie daje zamówienie
  produktu na każdy produkt (`external_source` `base`, `external_ref` `"<order_id>/<product_id>"`)
  i przelicza plan. Bez treści drukuje wszystko; z `products` wybiera pozycja po pozycji:
  `units` to ile sztuk produktu drukować (reszta trafia do `held` zamówienia i zostaje
  niedrukowana także po zmianach w Base), `have` to części, które już są (zdejmowane najpierw z
  półki produktu, reszta idzie do stanu jako sztuki bez drukarki, więc drukuje się tylko reszta).
  `have` to stan na całe zamówienie, nie dokładka: zamówienie pamięta oznaczone (`on_hand`) i
  kolejna zmiana dokłada lub odejmuje tylko różnicę. Na zatwierdzonym zamówieniu `have` to
  wszystko, co się dla niego liczy (także wydrukowane): mniej oddaje najpierw oznaczenia, potem
  sztuki na półkę i plan je dodrukowuje; z `had` (co było na ekranie) liczy się tylko różnica.
  Półka (`shelf` zamówienia: część -> sztuki, `shelf` przy stanie produktu) to stan, którego
  żadne zamówienie nie bierze samo: korekty stanu, to, czego nikt nie liczył, gdy przyszło nowe
  zamówienie, i zwrócone pudełka.
  To samo wywołanie na zatwierdzonym zamówieniu zmienia wybór (`units: 0` anuluje zamówienie
  produktu). `POST /base-sync/orders/{order_id}/reset` cofa przyjęcie albo pominięcie (zamówienie
  znowu czeka, części „mam” wracają na półkę albo wychodzą ze stanu, a to, co już było dla niego
  gotowe, wraca na półkę).
  `POST /base-sync/orders/{order_id}/skip` pomija czekające albo wycofuje zamówienie z produkcji;
  z `{"return_done": true}` gotowe dla niego produkty wracają na półkę, a ponowne `accept` cofa
  wycofanie i bierze je z powrotem. `POST /base-sync/orders/{order_id}/skip/preview` z tym samym
  ciałem mówi, co by się stało, niczego nie zapisując: `removed` (czekające wydruki, które znikną),
  `added` (płyty dodane w zamian dla zamówień ze wspólnej płyty), `printing` (drukujące się dla
  niego, dokończą się), `to_stock` (części, które zostaną na stanie bez zamówienia) i `done`
  (produkty gotowe dla niego). Lista czekających i zatwierdzonych jest w kolejności
  realizacji: najpierw oznaczone priorytetem, potem Allegro po terminie wysyłki (dziś, jutro, pojutrze,
  później), potem zamówienia bez terminu (sklep) od najstarszego; `?source=allegro` albo `?source=shop`
  zawęża do źródła. `PUT /base-sync/orders/{order_id}/priority` z `{"priority": true}` (albo `priority`
  w `accept`) oznacza zamówienie priorytetem: czekające pamięta go do wysłania, w produkcji od razu
  przelicza plan (409 na anulowanym albo spakowanym); odpowiedź jak przy `accept`. Każde
  zamówienie ma `label` (nick z Allegro albo krótki numer ze sklepu), `source_kind` (`allegro`
  albo `shop`), a pozycje miniaturę produktu (`has_thumbnail`, `thumbnail_version`). Zamówienie w
  produkcji ma `progress`: części produktu gotowe z potrzebnych (z tego `on_hand` z półki) i
  `estimated_ready_at` (bez prognozy `no_estimate_reason`, jak przy zamówieniu produktu); `missing` przy części to sztuki, których nie ma ani na stanie, ani w kolejce
  (wydruk usunięty, anulowany albo drukarka go nie przyjęła). `POST /base-sync/orders/{order_id}/requeue`
  wysyła takie zamówienie ponownie: przelicza plan jego produktów (409, gdy nie jest w produkcji).
  `GET /base-sync/orders/counts` zwraca liczby zamówień w każdym stanie, osobno z Allegro i ze sklepu.
  `state=open` to czekające i w produkcji razem (bez gotowych i spakowanych), w tej samej kolejności
  realizacji, i liczba `open` (`new` + `accepted`): tak listuje je strona Zamówienia („Do zrobienia”);
  `state=new` i `state=accepted` działają jak dotąd.
- **Zamówienie po kawałku**: `accept` z `{"start": ["sku-box-100-b"]}` wysyła do druku tylko te
  pozycje (`lines[].key`), pocięte czy nie, z produktem czy bez: zamówienie dostaje zamówienia
  produktów tylko dla nich, a reszta czeka na swoje „Drukuj” (kolejne `start` dokłada pozycje,
  `{"start_rest": true}` wysyła wszystkie). Produkt bez płyt (niepocięty) ma zamówienie od razu i
  rusza sam, gdy dostanie płyty (zapis produktu albo `POST /products/{id}/plates`, które wtedy
  przeliczają plan); pozycja bez produktu rusza po zmapowaniu SKU. Takie zamówienie ma
  `state: "accepted"` i `partial: true`, jest na liście `state=new` (z czekającymi, nie w
  `accepted`) i w liczbach `new`, a gotowe nie jest, dopóki jakaś pozycja do druku nie wyszła.
  Gdy wyjdą wszystkie, liczy się jak wysłane w całości (nowe pozycje z Base idą wtedy same).
  `POST /base-sync/orders/{order_id}/stop` z `{"keys": [...]}` cofa wysłanie pozycji (ich otwarte
  zamówienia produktów się anulują; 409 na zamówieniu, które nie jest w produkcji). Pozycja ma
  `started` (wysłana do druku) i `sliced` (produkt: każda część jest na płycie), a zamówienie w
  produkcji `stages`: na produkt `stage` (`printing`, `planned`, `done`, `unsliced` albo
  `waiting`), `printer_name`, `until` (koniec drukującej się płyty), `starts_at` (start następnej
  z prognozy kolejki) i liczby płyt drukujących się i czekających.
- **Potwierdzenie druku**: `accept` z `"hold": true` (tak drukuje strona Zamówienia) przyjmuje
  zamówienie i planuje je jak zwykle (`GET .../plates` pokazuje płyty i przyjmuje preferowaną
  drukarkę, `GET .../taken` to, co zabrało innym zamówieniom, gdy bez tego nie zdąży na termin
  albo ma priorytet; zwykle nic, bo nowe zamówienie nie bierze części, które inne już ma),
  ale zamówienia produktów, które otwiera, otwiera ponownie albo powiększa, czekają na
  potwierdzenie: ich zadania w kolejce czekają na Start z powodem „Waiting for its order's print
  to be confirmed on the Orders page” i scheduler ich nie wysyła. Odpowiedź ma `awaiting_confirm:
  true` i `confirm_by`, a zamówienie jest na liście (i w liczbach `new`) takie, jak przed drukiem.
  `POST /base-sync/orders/{order_id}/confirm` potwierdza (409, gdy nic nie czeka),
  `POST /base-sync/orders/{order_id}/cancel-print` przywraca zamówienie dokładnie do stanu sprzed
  druku (szkic, `held`, `on_hand`, wysłane pozycje; części „mam” wychodzą ze stanu), tak samo po
  15 minutach bez potwierdzenia. Druk, który nic nie dodaje do druku, niczego nie wstrzymuje.
  Inne zmiany zamówienia czekającego na potwierdzenie dają 409 (`skip` i `reset` najpierw je anulują).
- **Szkic** na zamówieniu czekającym: `POST /base-sync/orders/{order_id}/draft` z tym samym ciałem
  co `accept` zapisuje wybór („mam już dół”) bez wysyłania do druku: nic nie trafia do stanu ani
  do kolejki. Zamówienie pokazuje go jako `draft`, a `accept` bez treści wysyła go i czyści.
  Zapisy jednego zamówienia (`accept`, `draft`, `reset`, `skip`) serwer wykonuje po kolei
  (`base_sync.order_lock`, jeden proces backendu): każdy czyta to, co zatwierdził poprzedni, więc
  dwa równoczesne `accept` nie wstawią części „mam” dwa razy. Strona Zamówienia zapisuje szkic po
  jednym zapisie naraz, a „Drukuj” wysyła w `accept` wybór widoczny na ekranie.
- **Dla kogo drukujemy**: `GET /products/order-tags` mówi, dla których zamówień są czekające i
  drukowane zadania planera (`items`: id zadania kolejki → `{orders, for_stock}`, `printers`: id
  drukarki → to samo dla tego, co drukuje teraz), z etykietą, tytułem na najechanie (numer z Base;
  dla zamówienia wpisanego ręcznie: jego numer, gdy etykietą jest notatka, produkt z ilością, np.
  `Pudełko 9x19 ×5`, i notatka, gdy etykieta ją ucięła), źródłem i terminem; `for_stock`, gdy płyta nie jest dla żadnego zamówienia. Stan idzie
  do zamówień najpierw, potem zadania w kolejności druku, najbliższy termin pierwszy; jedna płyta
  bywa dla kilku zamówień. Dopóki zamówienie jest w którymś z tych statusów, zmiany pozycji w Base (ilość,
  nowa pozycja, dopisane SKU) idą za nim. Zamówienie, które wyszło z tych statusów i nie jest
  anulowane, jest **spakowane** (`packed: true`; przestawione na „do wysłania” albo „wysłane”):
  nic więcej się dla niego nie drukuje. Jego otwarte zamówienia produktów stają się gotowe i
  biorą to, co jest dla nich na stanie, przed innymi zamówieniami (to poszło do paczki; reszta
  była skądinąd), a czekające wydruki znikają z kolejki. Wadliwe znalezione potem przy sprawdzaniu
  go nie otwierają, a `accept` odpowiada 409. Spakowane są w `state=ready` po gotowych (najnowsze
  pierwsze), nie w `new` ani `accepted`, i w liczbach `ready`. Zamówienie w statusie anulowanych
  (`cancel_status_id`) anuluje otwarte zamówienia produktów, a jeśli było jeszcze w tych statusach
  (nie spakowane, nie wysłane), także gotowe: ich pudełka wracają na stan.
- **Termin** to termin wysyłki z platformy: `ship_date_to` z `getOrderTransactionData` w Base
  (dla Allegro koniec dnia, w którym trzeba wysłać). Bambuddy czyta go raz na zamówienie (do 40
  zamówień na odczyt, reszta przy następnym) i pokazuje jako `ship_by` w `GET /base-sync/orders`;
  poranne przenoszenie w Base („Pojutrze” → „Jutro” → „DZIŚ”) go nie zmienia, a termin wpisany
  ręcznie w zamówieniu produktu zostaje. Zamówienia bez terminu wysyłki (np. ze sklepu) mają
  termin `handling_days` dni roboczych od potwierdzenia.

```bash
# token (tylko do zapisu), statusy do pobierania, status anulowanych, włączenie
curl -s -X PUT "$BB/base-sync/settings" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"api_token": "<token z Base>", "status_ids": [100001, 100011, 100012],
       "cancel_status_id": 100002, "enabled": true}'

curl -s -X POST "$BB/base-sync/test" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{}'  # statusy i źródła
curl -s -X POST "$BB/base-sync/sync" -H "X-API-Key: $KEY"                    # odczyt teraz
curl -s "$BB/base-sync/orders?state=new" -H "X-API-Key: $KEY"                # czekające
curl -s "$BB/base-sync/orders?state=open" -H "X-API-Key: $KEY"               # czekające i w produkcji
curl -s -X POST "$BB/base-sync/orders/10000001/accept" -H "X-API-Key: $KEY"
# 1 z 2 pudełek, a góra do niego już jest
curl -s -X POST "$BB/base-sync/orders/10000001/accept" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"products": [{"product_id": 7, "units": 1, "have": [{"part_id": 21, "pieces": 1}]}]}'
curl -s -X PUT "$BB/base-sync/skus/SKU-STICKER-W" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"product_id": null}'
# tylko pudełko, reszta zamówienia poczeka (np. aż drugi produkt będzie pocięty)
curl -s -X POST "$BB/base-sync/orders/10000001/accept" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"start": ["sku-box-100-b"]}'
# wkładka zrobiona ręcznie (produktu jeszcze nie ma): mam ją dla tego zamówienia
curl -s -X POST "$BB/base-sync/orders/10000001/accept" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"lines": [{"key": "sku-insert-eva", "have": 1}]}'
```

Ustawienia (`GET/PUT /base-sync/settings`): `enabled`, `status_ids` (statusy do pobierania),
`cancel_status_id`, `sources`
(lista `"źródło:id"`, np. `"allegro:1111"`; pusta = wszystkie), `poll_minutes` (od 2), `auto_accept`,
`manual_start` (zadania czekają na ręczny start), `handling_days` (termin zamówień bez terminu
wysyłki z platformy = potwierdzenie + tyle dni roboczych; 0 = bez terminu; zmiana przelicza ich
terminy), `since` (tylko zamówienia
potwierdzone od tej chwili, UTC; ustawiane samo na „teraz” przy pierwszym wyborze statusów, `clear_since: true` bierze wszystkie, czyli ostatnie
3 miesiące, które zwraca Base), `api_token` (tylko zapis; odpowiedź ma `token_set`, `last_ok_at`,
`last_error`). Każdy odczyt czyta znów zamówienia z wybranych statusów (żeby widzieć zmiany), ale zamówienie
jest zapisane pod numerem z Base, więc nigdy nie dubluje się ani ono, ani jego druki. Zmiana ustawień i test połączenia wymagają uprawnienia do ustawień (konto, nie klucz).

## Ustawienia

`GET /products/settings`: `plate_cost_minutes` (koszt płyty w minutach), `prefer_margin_minutes`
i `prefer_margin_pct` (o ile wcześniej musi skończyć inna drukarka, żeby wygrać z preferowaną;
większe z dwóch, domyślnie 30 min i 25%), `filament_swap_minutes` (założenie lub wymiana szpuli,
domyślnie 10), `force_color` (zadania planera wymagają kolorów z pliku, domyślnie tak),
`hand_prints_count` (płyty wydrukowane ręcznie liczą się na stan i do zamówień, domyślnie nie;
włączenie liczy tylko zadania dołączone od tej chwili) i `sjf_enabled` (włączone „najkrótsze
najpierw”, kolejka może nie trzymać kolejności z planu). `PUT`
wymaga `plate_cost_minutes`, pozostałe pola są opcjonalne (pominięte zostają bez zmian); wymaga
uprawnienia do ustawień, więc tylko z konta, nie z klucza API.

Margines preferowanej drukarki decyduje też, kiedy rezerwacja planera ustępuje: zadanie „Dowolna”
idzie na inną drukarkę, gdy jego drukarka nie może go wziąć i nie skończy wydruku w ciągu tego
marginesu. W tym samym `GET/PUT /products/settings` są też `reservation_yield` (wiersz
`product_reservation_yield`; `false`: rezerwacje planera nie ustępują) i `learn_history` (wiersz
`product_learn_history`; `false`: czasy slicera, bez ryzyka), oba domyślnie `true`, na stronie w
Planowanie → Zaawansowane. Zwolnienie rezerwacji planera (`DELETE /queue/{id}/reservation`
albo „Zwolnij” w szczegółach zadania) jest trwałe: kolejne plany nie rezerwują tego zadania
ponownie, dopóki ktoś nie zarezerwuje go na osi czasu.
