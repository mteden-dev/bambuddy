# Fork mteden-dev/bambuddy

Prywatne poprawki nałożone na oficjalne wydania [maziggy/bambuddy](https://github.com/maziggy/bambuddy).

## Co tu jest

- **Branch `custom`** (domyślny w forku) = ostatnie wydanie upstream + lokalne commity:
  - ukrywanie presetów filamentu i wbudowanych nazw w oknie *Configure AMS Slot*,
  - edytowalna paleta szybkich kolorów (podgląd hexa po najechaniu, dodawanie, ukrywanie, kolejność),
  - przycisk *Drukuj* na karcie drukarki otwiera wybór pliku z biblioteki (foldery, szukanie, sortowanie,
    tylko pliki pocięte dla tej drukarki; plik dla P1S jest też na P1P, z plakietką „pocięty dla
    P1S”); wysyłanie nowego pliku to opcja w tym samym oknie,
  - drukowanie kilku plików jako osobne zadania na jednej drukarce: każdy plik ma własny panel
    mapowania filamentów; plik zmieniony w panelu dostaje to mapowanie, pozostałe jak dotąd
    dobiera scheduler przy starcie wydruku. Tray wybrany ręcznie w panelu idzie jako wymuszone
    nadpisanie filamentu („ten slot drukuje filament z tamtego traya”, typ i kolor), a nie jako
    sztywny tray z pominiętą kontrolą: zadanie może ruszyć po godzinach, gdy w trayu jest już inna
    szpula. Plik, którego filamentów nie udało się odczytać, dostaje linię o tym zamiast panelu,
  - wysyłanie z OrcaSlicer jak do SimplyPrint: bambuddy udaje hosta OctoPrint
    (`/api/version`, `/api/files/local`), plik czeka w folderze-skrzynce
    „OrcaSlicer”, a aplikacja pyta wysyłającego: drukuj / dodaj do kolejki /
    zapisz w plikach / odrzuć; jedno przesłanie dostaje jedną decyzję na wszystkich
    urządzeniach (inne pokazują „Obsłużone na innym urządzeniu”), odrzucenie ma „Cofnij”, a
    zamknięte okno zostawia przycisk „Z OrcaSlicer czeka: N” (szczegóły i ustawienia Orca w
    [ORCA_SLICER_UPLOAD.md](ORCA_SLICER_UPLOAD.md)),
  - w plikach (widok siatki i listy) podfoldery otwartego folderu są nad jego plikami, jak w
    SimplyPrint: klik otwiera folder, można na nie upuścić inny folder, mają to samo menu co w
    drzewku; folder z samymi podfolderami nie pokazuje już „Folder jest pusty”. Otwarty folder
    jest w adresie (`?folder=`): Wstecz wraca folder wyżej, a powrót do Plików z innej strony
    otwiera ostatni folder tej karty przeglądarki. Na ekranie dotykowym zaznaczenie ma dolny pasek
    akcji (reszta pod „Więcej”), chipy tagów tylko pokazują tagi, a folderów nie przeciąga się
    (służy do tego „Przenieś”); poniżej 480 px podfoldery chowają się pod przełącznikiem
    „Foldery (N)”,
  - **z upstream PR [#3643](https://github.com/maziggy/bambuddy/pull/3643)** (w upstream od
    1.4.0, `6f12662e4`; port forka wyrzucony przy rebase): grupa wersji („Grupuj jako wersje”) to
    jedna karta / wiersz w siatce, liście i kolumnach; wersje otwierają się w miejscu (lista,
    kolumny) albo w popoverze pod kartą (siatka, na telefonie dolny panel). Backend: lista plików
    ma `?with_variant_members=true`, a endpointy grup pokazują tylko wersje, które użytkownik
    może czytać, i zmianę grupy pozwalają tylko właścicielowi **wszystkich** jej aktywnych
    plików (albo z uprawnieniem update-all). Bez migracji bazy.
    Na wierzchu forka: do istniejącej grupy dodaje się wersję z menu grupy („Dodaj wersję…”:
    pocięte pliki z folderu, poza grupą, na drukarkę, dla której grupa nie ma jeszcze wersji) albo
    z paska zaznaczenia („Dodaj do grupy”: zaznaczone luźne pliki do zaznaczonej grupy); „Usuń z
    grupy” ma „Cofnij”, a na telefonie Wstecz zamyka dolny panel wersji. Masowy druk kilku grup
    pokazuje „Zadanie x z y” i przed pominięciem reszty pyta „Pominąć pozostałe zadania?”,
  - druk grupy wersji (na wierzchu #3643): okno druku ma przełącznik **Pierwsza wolna drukarka**
    (alternatywy jak dotąd, ale wersję można odznaczyć) / **Wybrane drukarki** (lista tylko
    drukarek, do których pasuje któraś wersja; każda zaznaczona dostaje osobne zadanie z wersją
    dla swojego modelu, dla P1P wersję P1S z ostrzeżeniem). W menu karty grupy jest
    **Drukuj na…**, a druk grupy z karty drukarki od razu bierze wersję dla tej drukarki.
    Gdy część drukarek odmówi, okno zostaje otwarte z podsumowaniem (w kolejce / nie dodano z
    powodem / jeszcze nie próbowano) i **„Ponów pozostałe”**; zaznaczone zostają tylko drukarki,
    które odmówiły. Okno otwarte ponownie dla tej samej grupy zaczyna od drukarek już dodanych
    (pokazane jako zrobione, „Zacznij od nowa” to kasuje), więc żadna para plik–drukarka nie
    trafia do kolejki dwa razy; stan trzyma przeglądarka przez 6 h w ramach sesji (sessionStorage).
    Tylko frontend, backend dostaje zwykłe zadania lub alternatywy,
  - **plik nigdy nie idzie na drukarkę innego modelu** (`services/printer_model_guard.py`, po
    29.11.2026: plik P1S wydrukował się na H2S i uszkodził dyszę i stół, a plik H2S na P1S;
    blokada upstream #2578 obejmowała tylko zadania „Dowolna <model>”). Kilka niezależnych
    bramek, każda wystarcza sama: (1) tuż przed wysłaniem, zanim powstanie archiwum, zużyje się
    plik z biblioteki, ruszy grzanie i upload, scheduler czyta sam plik 3MF (`slice_info.config`,
    `project_settings.config` i G-code płyty, do końca, jeśli trzeba) i odmawia, gdy którakolwiek
    deklaracja nie pasuje do modelu drukarki, gdy plik nie deklaruje żadnego modelu, nie da się
    go odczytać albo drukarka nie ma ustawionego modelu; zadanie kończy się błędem „Nie
    wysłano: …” z powiadomieniem; (2) zadanie przypięte do drukarki innego modelu (według
    metadanych w bazie) czeka w kolejce z powodem „przenieś zadanie na drukarkę X albo je
    anuluj” i nie jest wysyłane; (3) żaden zapis do bazy (`before_flush`) nie postawi
    czekającego zadania na drukarce, do której plik nie pasuje (nowe zadanie, zmiana drukarki
    albo pliku), a trasy kolejki (dodanie, edycja, edycja zbiorcza) odpowiadają wcześniej 400
    (zbiorcza pomija takie zadanie); dotyczy to też planera produktów (plan się nie uda, produkt
    zostaje jak był). Planer i tak dobiera płyty do drukarki, a nie odwrotnie (drukarka wygrywa,
    potem jej płyty; preferowana drukarka tylko przesuwa wybór drukarki, test na 300 farmach z
    preferencjami „na krzyż” modeli), a zadanie planera przesunięte kiedyś ręcznie na drukarkę
    innego modelu nie jest już „przesunięte ręcznie”: plan je zastępuje płytą dla pasującej
    drukarki, zamiast trzymać w kolejce na zawsze; (4) okno druku i edycji nie pokazuje drukarek innego modelu (nie ma już
    „pokaż wszystkie”, a gdy żadna nie pasuje, nie pokazuje żadnej) i odznacza taką, jeśli była
    wybrana. „Pasuje” to ten sam model albo rodzina X1/P1 (jak w upstream); nieznany model po
    którejkolwiek stronie nigdy nie pasuje w bramce (1). Tylko w testach plik bez deklaracji
    przechodzi (`REFUSE_UNDECLARED`, wyłączane w `tests/conftest.py`, bo atrapy plików w testach
    upstream to kilka bajtów); test pilnuje, że w kodzie jest włączone,
  - **tagi drukarek**: drukarka dostaje tagi z tego samego katalogu co pliki (Pliki → Tagi,
    masowo przez „Taguj” na pasku zaznaczenia) w oknie edycji drukarki, opcjonalnie z
    „Tylko zadania z tymi tagami”. Zadanie „Dowolna <model>” trafia tylko na drukarkę, która ma
    wszystkie jego tagi; drukarka „tylko z tagami” bierze wyłącznie zadania z którymś z jej tagów.
    Tagi zadania to tagi jego pliku, które ma jakaś drukarka (czytane przy każdym przebiegu
    kolejki, więc otagowanie plików kieruje też czekające zadania), chyba że w oknie druku
    zmieniono je dla tego zadania. Plik z takim tagiem otwiera okno druku na „Dowolna <model>”,
    ale tylko zamiast domyślnego wyboru: drukarki, z którą okno otwarto, ani wybranej przez
    użytkownika, zanim tagi doszły, tagi już nie podmieniają (linia w oknie mówi, gdy podmieniły).
    Tagi, których nie ma żadna aktywna drukarka modelu, dałyby zadanie czekające w nieskończoność:
    Drukuj czeka wtedy na „Zmień tagi” albo świadome „Dodaj mimo to”.
    Tagi widać na karcie drukarki, w kolejce i na miniaturze pliku pod etykietą typu (tagi
    drukarek wypełnione, z ikoną drukarki). Reguła: `services/printer_tags.py`, API
    `/printer-tags`, scheduler zawęża nią drukarki twórcy (dopasowanie, wybudzanie gniazdkiem,
    suszenie, przeniesienie przy braku filamentu).
    **Pierwszeństwo zamiast wymogu** (opcja „Zadania z tagiem mogą iść na inne drukarki, gdy ta
    jest zajęta”, `priority` w `/printer-tags`; na karcie „pierwszeństwo dla tagu”): tag, który
    mają tylko drukarki z tą opcją („miękki”, `soft_tags`), nie zamyka zadania na nich, tylko
    kieruje je tam najpierw. Tak działa drukarka na tacki (002: tag Tray, „tylko zadania z tymi
    tagami” i pierwszeństwo): drukuje tylko tacki, pudełka nigdy na nią nie idą, a tacka idzie na
    nią, chyba że inna drukarka zrobi ją wcześniej. W schedulerze to miękka rezerwacja bez wiersza
    (`QueueReservations.priority_printers`): najpierw drukarki z pierwszeństwem; gdy żadna nie
    może zacząć, inna P1S bierze tackę tylko wtedy, gdy żadna z nich nie drukuje z czasem do końca
    w marginesie preferencji planera (`max(prefer_minutes, prefer_pct % czasu tacki)`, domyślnie
    30 min / 25 %; ta sama reguła co ustępowanie rezerwacji planera, ale zawsze włączona).
    Drukarka z tagiem, która nie drukuje, a nie może wziąć tacki (płyta do zdjęcia, brak
    filamentu, offline), więc nie trzyma tacki. Własna rezerwacja zadania (planer, plan osi
    czasu) ma pierwszeństwo przed tagiem. Planer produktów: płyta z plikiem z takim tagiem może
    iść na każdą drukarkę modelu z preferencją drukarek z tagiem (`PlateOption.prefer`, jak
    preferencja ustawiona ręcznie, ale dla każdej płyty i w każdym planie: płyta poza nimi
    kosztuje margines w `_fixed_cost`, więc ulepszanie planu nie przerzuca tacek dla drobnego
    zysku). Oś czasu (`priority_printer_ids`), lista na karcie drukarki i „Dlaczego?”
    (`tag_priority_elsewhere`, fakt `tag_priority`, w planerze `tag_priority` /
    `tag_priority_overruled`) liczą to tak samo. Tag, który ma też drukarka bez tej opcji, zostaje
    wymogiem jak dotąd,
  - oś czasu kolejki jest pierwszą i domyślną zakładką kolejki (wybrana zakładka jest
    zapamiętywana); jej tory wypełniają wolną wysokość ekranu (po równo na drukarkę, 40–160 px
    na kafelek), a kafelek pokazuje tyle, ile się zmieści: od 48 px nazwa w dwóch liniach, od
    64 px osobno powód wstrzymania, zamówienia i godziny druku z czasem, od 92 px linia z
    filamentem (kolor, typ, gramy), „Dowolna <model>”, ręcznym startem i grupą (wąski kafelek
    oddaje ją nazwie), od 108 px trzy linie nazwy, godziny i czas druku w osobnych liniach (nic
    nie jest ucięte), a linia szczegółów może zająć dwie, od 136 px cztery linie nazwy, większa
    miniatura i tekst. Przed nazwą ikony mówią, dlaczego zadanie czeka (problem, ręczny start) i
    jak jest związane z drukarką, więc nic nie jest rozróżniane samym kolorem. Tekst ma
    pierwszeństwo: miniatura zajmuje najwyżej ćwierć szerokości kafelka, a na wąskim znika;
    nazwa jest bez „.gcode.3mf”. Dopóki nikt nie zmieni zoomu, oś pokazuje najwięcej godzin
    (do 24 h), przy których godzina ma co najmniej ok. 50 px zmierzonej szerokości toru (iPad
    w poziomie 12 h, nie 24 h); zoom zapamiętuje się dopiero po zmianie. Pasek narzędzi to jeden
    rząd, podsumowanie jest zwięzłe, a legenda i wskazówki są schowane pod „?” (otwarte tylko na
    dużym oknie, stan zapamiętany). To, co na Macu mówi dymek po najechaniu, na dotyku mówi
    stuknięcie: czekanie płyty, zaznaczenie obecności/nieobecności i „chyba nikogo nie ma”
    pokazują dymek z godziną i powodem; kafelek otwiera szczegóły także po przytrzymaniu (palec
    trzymany chwilę zaczyna przeciąganie, ale przeciągnięcie, które prawie się nie ruszyło, jest
    stuknięciem). Szczypanie na touchpadzie działa też w Safari (zdarzenia gesture), a przesunięcie
    dwoma palcami w bok przewija tor, a na jego końcu przesuwa okno osi o całe kroki, zamiast
    cofać stronę. Link `/queue?tab=timeline&item=<id>` (np. z Produktów) otwiera szczegóły tego
    zadania, raz; nieistniejące niczego nie otwiera,
  - oś czasu kolejki pokazuje całą kolejkę: zadania „Dowolna <model>” stoją na drukarce, którą
    według prognozy dostaną (przerywana ramka; przypięte do drukarki mają pełną ramkę i pinezkę).
    Prognozę liczy backend (`GET /queue/forecast`, `services/queue_forecast.py`): drukarka, która
    zwolni się pierwsza, bierze pierwsze pasujące zadanie w kolejności schedulera (SJF, kolejność
    wyboru drukarek, lokalizacja, tagi drukarek, drukarki twórcy, offline bez wtyczki Auto On).
    Zadania wstrzymane (brak filamentu itp.) są pod osią z powodem; przypięte,
    które czekają tylko na potwierdzenie czystego stołu, zostają na pasie swojej drukarki.
    Zadanie z ręcznym startem stoi na pasie od chwili, gdy ktoś ma być na miejscu i kliknąć
    Start (`PlateTurnaround.someone_there`: godziny obsady, typowe czekanie płyty, „chyba nikogo
    nie ma”), z ikoną dłoni; do tego czasu nie blokuje zadań za nim, jak zadanie zaplanowane.
    **Tryb planu**: przeciąganie nierozpoczętego zadania niczego nie zapisuje, tylko układa plan
    (znacznik pokazuje szczelinę; zadanie wchodzi przed kafelek po prawej, na swoim pasie albo
    innej drukarki, kolejne na tym pasie się przesuwają, reszta stoi). Pasek planu: liczba zmian,
    „wszystko gotowe” przed/po, Cofnij / Odrzuć / Zastosuj; przesunięte zadanie ma białą
    przerywaną obwódkę. **Zastosuj** (`POST /queue/plan`, `services/queue_plan.py`) rezerwuje
    każde przesunięte zadanie „Dowolna” na drukarce, na której stoi (i każde, które inaczej
    wzięłaby inna drukarka, bo jej pas skończy się wcześniej), oraz układa kolejkę według startów
    z planu, więc prognoza i scheduler biorą zadania tak, jak je ułożono. Wysyła tylko pasy, które
    użytkownik zmienił (zadania z pozostałych zostają na swoich miejscach), a toast wymienia
    zadania, które zarezerwował. Plan ułożony na starych danych (zadanie, którego nikt nie
    ruszał, zmieniło pas lub miejsce, doszło albo zniknęło) jest oznaczony **„Plan nieaktualny”**
    i zanim da się go zastosować, trzeba go odświeżyć („Odśwież plan” nakłada przesunięcia na
    kolejkę taką, jaka jest teraz) albo odrzucić. **Rezerwacja** (`services/queue_reservations.py`,
    tabela `custom_queue_reservations`) to miękkie przypięcie: scheduler daje zadaniu tylko tę
    drukarkę (czeka na nią jak przypięte, np. aż ktoś zdejmie płytę), zadanie dalej jest
    „Dowolna”; rezerwacja kończy się startem zadania, przypięciem, zmianą modelu/lokalizacji
    albo „Zwolnij” w szczegółach, i nie obowiązuje, gdy drukarka nie może drukować (wyłączona,
    offline bez gniazdka Auto On, inny model, poza lokalizacją, drukarki twórcy, tagi).
    Rezerwacje zakłada też planer produktów (kolumna `source`: „plan”, „user” albo „released”),
    a jego rezerwacja **ustępuje**: gdy w przebiegu kolejki jego drukarka nie może wziąć zadania
    i nie kończy wydruku w ciągu marginesu preferowanej drukarki (większe z 30 min i 25% czasu
    druku zadania, z Planowania), scheduler w tym samym przebiegu daje je innej pasującej
    drukarce, a prognoza na osi pokazuje to samo. Rezerwacja z osi czasu nie ustępuje nigdy.
    „Zastosuj” zastępuje rezerwację planera tylko na zadaniach, które użytkownik przesunął;
    rezerwacji planera na zadaniach nieruszanych nie robi twardymi, więc dalej mogą ustąpić.
    „Zwolnij” na zadaniu planera jest trwałe: wiersz zostaje jako „released”, który niczego nie
    rezerwuje, a kolejne przeliczenia planu nie rezerwują tego zadania ponownie; zastępuje go
    dopiero rezerwacja zrobiona na osi czasu. Ustępowanie wyłącza przełącznik „Rezerwacje planera
    ustępują” w Planowanie → Zaawansowane (wiersz `product_reservation_yield`). Prognoza podaje
    przy każdej rezerwacji `source`, `soft` (rezerwacja planera, która może ustąpić) i `placed`
    (prognoza stawia zadanie na tej drukarce), a oś pokazuje trzy stany: **twarda** rezerwacja
    (z osi albo planera, który nie ustępuje) to bursztynowy kafelek z pełną ramką i kłódką na
    jej drukarce; **miękka** rezerwacja planera, którą prognoza trzyma, to przerywana bursztynowa
    ramka z zakładką („Planista produktów woli …”); rezerwacja, która **ustąpiła**, to kafelek
    tam, gdzie postawiła go prognoza, z przekreśloną zakładką, a szczegóły mówią, którą drukarkę
    wybrał planista i dlaczego ustąpił. Karta drukarki pokazuje zadanie zarezerwowane na niej, a
    zadanie z miękką rezerwacją planera także na innych drukarkach, gdy jego drukarka jest zajęta
    dłużej niż margines (wtedy i tak by ustąpiło). Przypięte zostaje na swoim pasie, a drukarki, na które nie wolno, są
    wyszarzone z powodem. Klik w kafelek otwiera szczegóły zadania (duża miniatura, gdzie i kiedy,
    czas, waga, filament, tagi, rezerwacja) z przypinaniem do wybranej drukarki, odpinaniem,
    zwalnianiem rezerwacji, edycją i usuwaniem lub zatrzymaniem. Przy „najkrótsze najpierw”
    planu się nie układa. Zadanie z wersjami
    („Dowolna P1S / H2S”) pokazuje na kafelku i w szczegółach wersję, którą weźmie jego drukarka
    (nazwa, miniatura, czas druku tego pliku, „Dowolna H2S”). Oś ma zoom od 4 h do 3 dni:
    lupy +/−, Ctrl + kółko lub szczypanie na touchpadzie i dwoma palcami na telefonie (czas pod
    kursorem zostaje na miejscu); poziom zapamiętuje przeglądarka. **Godziny obsady** (przycisk
    na osi, `GET/PUT /queue/staffed-hours`, `services/staffed_hours.py`): kiedy ktoś jest na
    miejscu, osobno na każdy dzień tygodnia w strefie czasowej farmy (zmiana może iść przez
    północ), i ile trwa zdjęcie płyty. Przy włączonym potwierdzaniu czystego stołu prognoza
    zakłada, że drukarka po wydruku startuje dopiero, gdy ktoś przyjdzie i zdejmie płytę
    (np. wydruk kończący się o 3:00 czeka do rana); dotyczy też drukarek, które teraz drukują
    albo czekają na zdjęcie płyty, oraz kolejności z „Zastosuj”. Na osi godziny bez obsady są
    zacieniowane, a czekanie na zdjęcie płyty to kreskowany odcinek. Scheduler się nie zmienia
    (i tak czeka na potwierdzenie); bez potwierdzania godziny nie zmieniają prognozy. **Nauka z
    historii** (domyślnie włączona, przełącznik w tym samym oknie, `services/plate_clears.py`),
    bo nikt nie oznacza przerw: każde zdjęcie płyty trafia do tabeli `custom_plate_clears`
    (koniec wydruku, zdjęcie płyty, czy coś czekało w kolejce, czy zdjął człowiek; zapis z
    `printer_manager.set_awaiting_plate_clear`), a przed jej powstaniem prognoza bierze
    historię wydruków (koniec wydruku → start następnego zadania, które już czekało). Z 8 tygodni
    liczy typowy czas oczekiwania płyty na każdą godzinę tygodnia i wydłuża nim kreskowany
    odcinek. Na żywo: płyta czekająca dużo dłużej niż zwykle o tej porze (min. 30 min) znaczy, że
    nikogo nie ma, więc wszystkie płyty czekają do przewidywanego powrotu (napis „Chyba nikogo
    nie ma” na osi); płyta zdjęta przed chwilą znaczy, że ktoś jest, więc wydruk kończący się w
    ciągu 30 min dostaje tylko czas zdjęcia. Płyta, która już czeka, a jej przewidywane zdjęcie
    wypada w zaznaczonej nieobecności, czeka do końca nieobecności, jak wydruk kończący się w
    nieobecności (drukarka zostawiona z płytą wieczorem nie rusza w prognozie i w planie
    produktów w środku nocy). W oknie godzin obsady jest mapa typowych czasów
    7 × 24 (stuknięcie w godzinę mówi pod mapą, ile zwykle wtedy czeka płyta). W kalendarzu
    tego okna palec maluje zaznaczenia (tu jestem / mnie nie ma) tylko po „Edytuj zaznaczenia”,
    inaczej przesunięcie przewija okno, a stuknięcie wybiera zaznaczenie; myszą maluje się zawsze.
    Zamknięcie ze zmianami (Anuluj, tło, Escape) pyta „Odrzucić zmiany?”, a na telefonie okno jest
    dolnym panelem, który zamyka też systemowe Wstecz, przez to samo pytanie. Na telefonie oś
    przewija się w poziomie. Bez zmian w bazie poza jednym wierszem
    ustawień (`queue_staffed_hours`) i tabelą `custom_plate_clears`,
  - **co ruszy po opróżnieniu płyty**: dla każdej drukarki czekającej na opróżnienie płyty
    prognoza liczy, co weźmie, gdy płyty zostaną opróżnione **razem** (`assign_on_clear` w
    `services/queue_forecast.py`: jeden przebieg schedulera z tymi drukarkami wolnymi naraz, zadania
    w kolejności, wersje zadania po kolei, czyli plik P1S przed H2S, drukarki modelu w kolejności
    wyboru; bez zadań z ręcznym startem i zaplanowanych na później). To zadanie „Dowolna” prognoza
    trzyma na pasie tej drukarki (`ForecastJob.on_clear_printer_id`, tylko w prognozie, nic nie
    zapisuje), więc karta drukarki, jej pas na osi i planer produktów mówią to samo, a przeciągnięcie
    na osi innego zadania przed nie (tryb planu) sprawia, że drukarka weźmie tamto, a „Dowolna”
    pójdzie gdzie indziej (przy „Zastosuj” przypisanie liczy się od nowa w nowej kolejności; zadanie
    przesunięte na inny pas jest rezerwowane jak dotąd). Start na pasie idzie za przewidywanym
    czasem opróżnienia płyty tej drukarki. Osobno prognoza liczy, co drukarka weźmie, gdy jej płytę
    opróżnisz **pierwszą** (`take_on_clear`), i gdy to coś innego (zadanie z pasa innej drukarki
    czekającej na płytę), mówi to: karta „Jeśli opróżnisz ją przed 004, weźmie …”, na osi
    bursztynowy przerywany kafelek z ⚠ na pasie tej drukarki od teraz (legenda „Po opróżnieniu
    płyty teraz”), w szczegółach zadania ramka „Opróżnisz płytę na 006 BigBoy pierwszą – wydrukuje
    się na niej” z „Zostaw na <drukarka z osi>”, w liście kolejki znacznik „Po opróżnieniu płyty:
    004, 006 BigBoy”. API: `on_clear` w `GET /queue/forecast` (`item_id` razem, `first_item_id`
    pierwsza). „Następny w kolejce” pokazuje zadanie z pasa, przy zadaniu „Dowolna” model i gdzie
    jest na osi („oś czasu: tutaj, 18:32”) oraz link do jego szczegółów (`/queue?item=<id>`); toast
    po „Płyta wyczyszczona” mówi, co startuje. Zadanie z wersjami nie da się przypiąć, więc
    szczegóły mają „Zarezerwuj dla drukarki” (`PUT /queue/{id}/reservation`, twarda rezerwacja
    użytkownika bez ruszania kolejności). Lista drukarki (`GET /queue/?printer_id=`,
    `/bulk/printer-queues`) obejmuje też zadania „Dowolna”, które mają wersję dla jej modelu
    (wcześniej H2S nie widziała zadania „Dowolna P1S / H2S”, choć oś stawiała je na niej),
  - **start rozłożony w czasie dla całej kolejki** (`services/start_stagger.py`): upstreamowy
    „Start rozłożony w czasie” (#752) tylko przesuwa `scheduled_time` partii wysłanej z okna druku
    na kilka drukarek; scheduler nie rozkładał niczego, więc 30.11.2026 pięć płyt wyczyszczonych
    w minutę dało pięć startów w 55 s. Przełącznik „Rozkładaj każdy start z kolejki”
    (`queue_stagger_enabled`, domyślnie wyłączony) w Ustawienia → Kolejka sprawia, że scheduler
    uruchamia najwyżej `stagger_group_size` wydruków w każdym oknie `stagger_interval_minutes`
    (te same dwie liczby co w oknie druku), niezależnie od tego, co je uruchamia. Start to zadanie
    z `started_at` w oknie, zadanie w trakcie wysyłania (`dispatching_at` / `_inflight`) i zadanie
    wybrane w tym przebiegu; liczone z bazy w każdym przebiegu, więc restart nie otwiera bramki.
    Wydruki uruchomione poza kolejką się nie liczą. Zadanie ponad limit zostaje na swoim miejscu
    (przypięte trzyma drukarkę, „Dowolna” nie dostaje drukarki w tym przebiegu) z powodem
    `Staggered start: starts in N min (G per M min)` („Start rozłożony w czasie: ruszy za N min”),
    który czyta się jak „Busy”: bez powiadomienia, a prognoza zostawia zadanie na pasie. W śladzie
    decyzji kod `staggered_start` (fakty `starts_at`, `recent_starts`),
  - **godziny drukarki przepisane z jej licznika** (`services/printer_hours.py`,
    `PrinterHoursDialog`): godziny na karcie liczy Bambuddy (`runtime_seconds`, tylko gdy
    widzi drukarkę połączoną i w stanie RUNNING, plus `print_hours_offset`), więc brakuje
    w nich wydruków sprzed dodania drukarki i z czasu, gdy Bambuddy było wyłączone. Od tych
    godzin zależą terminy konserwacji i kolejność drukarek dla zadań „Dowolna <model>”
    (`model_dispatch_order`, domyślnie najmniej godzin pierwsza). Stuknięcie w godziny na
    karcie (widok rozszerzony) albo „Ustaw” w Informacjach o drukarce otwiera okno, w które
    przepisuje się licznik z drukarki; `PATCH /maintenance/printers/{id}/hours` ustawia offset
    tak, żeby suma się zgadzała, także poniżej licznika Bambuddy (upstream obcinał offset do
    zera; ujemna suma daje 422). Kiedy i na ile ustawiono, trzyma wiersz ustawień
    `printer_hours_set`; karta pisze „ustawione 30.11, +14 h”, przegląd konserwacji zwraca
    `hours_set_at` i `hours_set_total`, a „Dlaczego?” w kolejce przy drukarkach zadania
    „Dowolna” podaje godziny i ich źródło („z drukarki, ustawione 30.11” albo „licznik
    Bambuddy”), gdy kolejność idzie po godzinach. Automatycznego odczytu nie ma: w statusie
    MQTT nie ma łącznego czasu maszyny (jest tylko `p_t` dyszy H2C).
  - **wstrzymanie za brak filamentu (Filament hold)**: upstreamowa blokada (#2799) wstrzymuje
    zadanie, gdy żaden tray nie ma filamentu z pliku („Needs PETG #408002”, „Potrzebny filament”),
    ale robi to dopiero, gdy drukarka jest wolna i płyta potwierdzona, i potem już nie patrzy:
    30.11.2026 dwie płyty zamówienia przypięte do 003 przez 20 minut mówiły tylko „Czeka na
    potwierdzenie pustej płyty”, a po załadowaniu zielonego i Starcie pierwszej druga dalej
    mówiła „Needs PETG #408002” obok drukującej zielonej szpuli (przeliczenie kolejki nic nie
    zmieniało). Teraz: (1) pierwsze przypięte zadanie każdej drukarki, która drukuje albo czeka
    na płytę, jest w każdym przebiegu dopasowane do tego, co jest załadowane (to samo pytanie co
    przycisk Start, `_missing_filament`), i brak dopisuje się do powodu: `Busy: 003 | Needs PETG
    #408002`. Karta drukarki pokazuje to na czerwono („Potrzebny filament: …”, bez przycisku
    Start, bo zadanie ruszy samo), raz idzie powiadomienie, a blokada, która potem wstrzyma
    zadanie z tym samym brakiem, drugiego nie wysyła. (2) Zadanie wstrzymane przez blokadę jest
    sprawdzane w każdym przebiegu: lista braków się aktualizuje; gdy wszystko jest, a drukarka nie
    może go jeszcze uruchomić (drukuje, płyta do potwierdzenia, wyłączona, zajęta przez inne
    zadanie), blokada znika i zadanie czeka w kolejce jak każde inne; gdy drukarka mogłaby je
    uruchomić od razu, zostaje wstrzymane z powodem `Filament loaded — press Start` („Filament
    załadowany — naciśnij Start”, fioletowe, nie czerwone) i rusza po Starcie, bo ktoś może być
    jeszcze przy AMS. Brak danych (brak statusu, trayów, nieczytelny plik) niczego nie zmienia.
    Od 1.4.0 (#3590) powód blokady nazywa drukarkę („003 needs PETG #408002”); fork czyta oba
    zapisy (`_is_any_unmatched_hold_reason`, ten sam kształt co `needsOn` na stronie kolejki;
    nazwa drukarki, której ten kształt nie mieści, np. z nawiasem, jest rozpoznawana na niej
    samej), także gdy zadanie przeniesiono na inną drukarkę: sprawdza je wtedy na nowej
    i przepisuje powód na jej nazwę, a zadaniu bez drukarki („Dowolna P1S”) zostaje samo
    „Needs …”. Drukarka w trybie konserwacji (#3922) nie mówi „naciśnij Start”, zadanie
    wraca do kolejki i czeka na koniec konserwacji. Gdy powód się zmienia, rekord „Do zrobienia”
    (#3615) jest budowany od nowa, a nie przenoszony z poprzedniego przebiegu.
    Przejście na „Filament załadowany” idzie raz powiadomieniem „zadanie czeka” (z nazwą drukarki),
    a karta drukarki i szczegóły zadania pokazują je na zielono, z ikoną „gotowe” i bez „Nie ruszy
    samo”. Załadowana za lekka szpula od razu mówi gramy („Short of filament: …”, zadanie dostaje
    `filament_short`), zamiast „załadowany” i odmowy przy Starcie. **Blokada za krótką szpulę**
    (`filament_short`) jest sprawdzana tak samo (4.12.2026: na 004 zadanie wstrzymane wieczorem
    za 80 g zielonego w A3 dalej mówiło „Za mało filamentu na przypisanej szpuli” następnego dnia,
    gdy zielonego nie było wcale, i dalej po włożeniu pełnej rolki do A2): szpula wyjęta → „Needs
    PETG #408002” („Brak…”; flaga zostaje, żeby #3137 mógł przenieść zadanie „Dowolna”); dalej za lekka → gramy na teraz; wystarczy → jak wyżej
    (załadowany i Start albo powrót do kolejki). Szpula bez wagi w ewidencji nie zdejmuje blokady
    sama (zadanie zostaje „Filament załadowany — naciśnij Start” z flagą), bo wstrzymano je właśnie
    za ilość. Powód sprzed wstrzymania („Waiting for plate confirmation | …”) nie wraca. Wiersz
    kolejki pokazuje wtedy powód zamiast plakietki. Start waży szpule na trayach, które zadanie
    dostałoby teraz (`mapping_for_start`), a nie na zapisanym mapowaniu: 004 miało zapisane `[2]`
    (A3), w którym był już czarny. Zadań wstrzymanych celowo, „Drukuj mimo to” i „Dowolna” bez
    drukarki to nie dotyczy. W śladzie decyzji fakty `needs_loading` i `filament_hold`. Toast po
    Starcie mówi, że kolejka wyśle wydruk, gdy drukarka będzie wolna (sprawdza co 30 s),
  - **za lekka szpula powiedziana z wyprzedzeniem**: gramy liczyła tylko blokada `filament_short`
    przy wysyłce, czyli po potwierdzeniu płyty: 30.11.2026 na 005 następne zadanie (9mm Bottom,
    106 g zielonego PETG) czekało na płytę przy zielonej szpuli z 83 g i nic tego nie mówiło
    (planer wiedział, `spool=change`). Teraz, gdy przy tym samym pierwszym przypiętym zadaniu
    drukarki, która drukuje albo czeka na płytę, wszystkie sloty mają tray, szpule są ważone jak
    przy blokadzie (`_short_filament` → `compute_deficit_for_queue_item` z mapowaniem z wyprzedzenia,
    ten sam zapas % i „każdy slot na swojej szpuli”, poza drukarkami z tagiem Tray, które sumują),
    a za lekka dopisuje się do powodu:
    `… | Short of filament: PETG #408002 (112 g needed, 83 g left)` („Za mało filamentu na
    szpuli: … (potrzeba 112 g, zostało 83 g)”, gramy z zapasem). Karta drukarki pokazuje to na
    czerwono, toast po „płyta pusta” ostrzega, że zadanie samo nie ruszy. Powiadomienie idzie
    raz, także gdy zadanie już czekało na płytę (nowa prośba o filament w powodzie, porównywana
    bez gramów: `_filament_asks`), a blokada, która potem wstrzyma zadanie, drugiego nie wysyła.
    Ważone jest tylko to pierwsze zadanie, ze stanem szpul na teraz (zużycie trwającego druku
    księguje się po jego końcu). Fakt w śladzie decyzji: `short_ahead`.
  - **„Drukuj mimo to” tylko dla szpul, przy których kliknięto**: 12.12.2026 na 004 dwie płyty
    FDE (Bottom 98 g, Top 69 g) dodano o 09:19 z „Drukuj mimo to” przy szpuli z 60 g w A3, bo
    „Anuluj” w oknie „Za mało filamentu” wycofywał też zadania na 001 i 003. Zgoda działała bez
    końca: Bottom ruszył o 13:53 i skończył się w połowie, a Top po potwierdzeniu płyty o 20:30
    poszedł z `[2, 0]` na pusty A3. Teraz: (1) okno ma trzeci przycisk **„Dodaj i czekaj na
    szpulę”** (na górze, zielony; przyciski jeden pod drugim, bo trzy obok siebie nie mieszczą się
    na telefonie): zadania idą do kolejki bez zgody, a krótkie kolejka wstrzymuje jak każde
    (`filament_short`) i puszcza po włożeniu szpuli, która wystarczy. Przy samych slotach bez
    liczonej ilości przycisku nie ma, bo kolejka nie ma czego pilnować. (2) Kolejka przy pierwszym
    przebiegu ze zgodą zapisuje szpulę każdego traya, z którego płyta drukuje
    (`print_anyway_spools`), i cofa zgodę, gdy tray jest pusty albo ma inną szpulę; zadanie jest
    wtedy sprawdzane jak każde inne. Tray pusty w chwili zgody nie jest zapisany (jego załadowania
    zgoda właśnie czekała). Zapis znika przy zmianie zgody, mapowania albo drukarki. W śladzie
    fakt `print_anyway_taken_back`. (3) Slot z wymuszonym kolorem na pustym trayu AMS jest
    konfliktem także przy zgodzie (`_stored_mapping_conflict`), więc mapowanie liczy się od nowa i
    zadanie czeka na kolor („Needs PETG #E2DF60”), a Start odmawia „Drukuj mimo to”. Logika:
    `services/print_anyway.py`, testy `test_print_anyway_spools_fork.py`.
  - **szpule slotów** (licznik filamentu bez numerów, tagów i QR): rolka w slocie AMS bez
    przypisanej szpuli świeci się na karcie drukarki (niebieski pierścień i plakietka „NOWA”);
    nic nie świeci, dopóki karta nie zna trybu magazynu i przypisań slotów. Pod rzędem AMS jedna
    linia wypisuje, o co pytają sloty („A2: nowa szpula · A4: ta sama?”), bo pierścień i plakietkę
    potrafi zasłonić pierścień aktywnego slotu albo są za małe na telefonie; stuknięcie w pozycję
    otwiera odpowiedź. „Nowa szpula…” w karcie slotu otwiera okno konfiguracji slotu (preset,
    profil K, kolor) z wyborem ilości: **pełna 1 kg**, inna ilość w gramach (1–5000 g, backend też
    odrzuca więcej niż 5000) albo **przywrócenie** wcześniej wyjętej szpuli z jej resztą. Lista do
    przywrócenia pokazuje najpierw szpule typu slotu, a pozostałe pod „Inne” („Pokaż wszystkie”);
    wybrana szpula ustawia slot na swój preset, kolor i profil K, a gdy preset lub kolor
    zmieniono potem w oknie, okno ostrzega, że zapis przemianuje szpulę. Szpuli, która w tym
    czasie liczy się w innym slocie, przywrócić się nie da (409 „This roll is in another slot
    now”), zamiast po cichu wyjąć ją z tamtego slotu. Karta slotu zamyka się, gdy akcja otwiera
    okno, a tam, gdzie szpule slotów nie działają, mówi dlaczego (tryb Spoolman, szpula
    zewnętrzna, szpula Bambu z RFID). Po zapisie
    slot dostaje zwykłą szpulę magazynu z `data_origin = "slot_quick"`, więc zużycie liczy
    istniejący tracker (gramy z 3MF, przerwany wydruk do warstwy), a braki sprawdza istniejąca
    kontrola przed drukiem. Szpula slotu odpięta od slotu (slot pusty 2 min poza drukiem, slot
    przestawiony na inny filament, ręczne odpięcie) trafia do archiwum z resztą gramów. Slot
    opróżniony i napełniony, zanim szpula się odpięła (szybka podmiana, dołożenie po runoucie w
    trakcie druku), pyta „Ta sama szpula?” (fioletowa przerywana obwódka i plakietka „?”; obwódkę
    widać obok każdego innego pierścienia, także na aktywnym slocie, a bursztyn zostaje dla slotu,
    na który czeka wstrzymany wydruk): „Ta sama szpula” liczy dalej, „Nowa szpula…” zakłada nową.
    Śledzona szpula slotu ma w karcie „Popraw pozostałą ilość”; gdy slot zasila trwający wydruk,
    okno ostrzega, że po jego końcu odejmie się całe zużycie, także sprzed poprawki.
    Zużyta szpula slotu (≤ 5 g) z rolką w slocie też świeci jako „NOWA”, a „Nowa szpula…” jest
    w karcie każdego slotu z rolką (poza RFID Bambu), świecącego czy nie: podmiany w czasie
    restartu backendu (Redeploy) albo zbyt szybkiej, by AMS zgłosił pusty slot, serwer nie widzi.
    „Popraw pozostałą ilość” jest przy każdej szpuli magazynu przypisanej do slotu, także rolce
    Bambu z RFID, którą AMS potrafi zgłosić jako pustą (refill na starej szpuli z tagiem); po
    poprawce waga jest zablokowana przed synchronizacją z remain% AMS (`weight_locked`).
    Kontrola braków dostała dwa ustawienia (Ustawienia → Kontrola filamentu): **każdy slot
    osobno** (nie liczy szpul, na które przełączyłby AMS Filament Backup, bo przełączenie zostawia
    ślad na wydruku; sam backup na drukarce zostaje) i **zapas** w procentach ponad gramy z pliku
    (domyślnie 5 %). Obie działają w schedulerze, przy Start w kolejce i w oknie druku; okno druku
    pyta też o slot AMS, którego ilości nikt nie liczy. Wyjątek: drukarka z tagiem drukarki
    **Tray** (nazwa bez względu na wielkość liter, `POOLED_PRINTER_TAG`) sumuje szpule tego samego
    filamentu jak upstream przy włączonym backupie, bo na tackach przejście na kolejną szpulę w
    trakcie druku jest chciane (`CheckSettings.per_slot_on(printer_id)`; okno druku dostaje to per
    drukarka w `per_slot` z `/printers/{id}/inventory-remain`, planer w `filament_pools`). Dwa filamenty pliku zmapowane na jeden slot
    są ważone razem. Tylko wbudowany magazyn (nie Spoolman; karta ustawień to mówi). Ukrycie
    presetu w oknie konfiguracji slotu ma „Cofnij” w toaście. Logika: `services/slot_spools.py`,
    API `/slot-spools`,
  - **która z kilku pasujących szpul**: przy kilku trayach z tym samym filamentem kolejka nie bierze
    już pierwszego w kolejności slotów. Drukarka z tagiem **Tray** (z włączonym AMS Filament Backup)
    bierze **najpustszą** szpulę, żeby końcówki się zużywały, a backup przechodzi na kolejną.
    Każda inna drukarka bierze **najmniejszą szpulę, na której zmieści się cały slot** (gramy
    z pliku plus zapas kontroli), potem szpule bez ilości w ewidencji, a na końcu za małe,
    od największej; wtedy kontrola filamentu i tak wstrzyma zadanie. **Szpula zewnętrzna bez szpuli
    w ewidencji** idzie w obu trybach na sam koniec, za każdym trayem AMS (także za za małym): P1S
    raportuje na uchwycie zewnętrznym ostatnio ustawiony filament, nawet gdy nic tam nie wisi, a bez
    ilości kontrola jej nie waży (13.12.2026 003 wysłała pudełko 9x19 na taki „czarny” external
    zamiast na 14 g w A3 i padła z „External filament is missing”). Gdy pasuje tylko ona, dalej jest
    brana; z przypisaną szpulą ważona jak każdy tray. W kubełkach, które biorą najbliższy kolor
    (podobny kolor, a od 1.4.0 (#3917) także zapasowe „ten sam profil w innym kolorze” i „ten sam
    typ”), sama kolejność rozstrzyga tylko remisy, więc taki external przegrywa tam z każdym trayem
    AMS z kubełka, nawet jeśli ma bliższy kolor (`TrayChoice.unproven_external`,
    `nearestUnprovenExternalLast`). Gdy AMS ma kolor slotu (dokładny albo podobny), nawet
    dokładny kolor na takim externalu nie wygrywa: liczy się wtedy jak kolor podobny, za AMS
    (`ams_has_colour`, `exactColourPick`); external ze szpulą w ewidencji w dokładnym kolorze
    dalej wygrywa z podobnym. Tak samo w slocie z
    wymuszonym kolorem (płyty produktów): sortowanie „ten sam hex najpierw” i „tray z profilem
    z pliku najpierw” stawia taki external za trayami AMS; a profil (`tray_info_idx`), który ma
    tylko on, nie wygrywa z trayem AMS w kolorze slotu (`_ams_tray_of_the_colour`). Okno druku
    dostaje gramy, którymi kolejność schedulera waży traye (`tray_choice.left_g`, z externalami),
    więc i tam external ze szpulą w ewidencji jest ważony jak każdy tray. Ilości są te same, które waży
    kontrola (`build_slot_materials`). Zmienia się tylko kolejność w obrębie jednego kubełka
    dopasowania: tray wskazany przez `tray_info_idx` i dokładny kolor dalej wygrywają. Działa
    w schedulerze, w planerze produktów (`PrinterSpools.choice`) i w automatycznym mapowaniu okna
    druku (`tray_choice` z `/printers/{id}/inventory-remain`). Ślad decyzji pokazuje tryb w faktach
    `ams.mapping` (`tray_choice`) i gramy przy wybranym trayu i alternatywach (`left_g`). Włączone
    globalnie ustawienie upstream „Preferuj najmniejszą pozostałą ilość filamentu” ma pierwszeństwo:
    wtedy każda drukarka z backupem bierze najpustszą. Logika: `services/tray_choice.py`,
  - **te same kolory i profile** (Ustawienia → Filament, jak scalanie w SimplyPrint): grupy
    kolorów (np. stary i nowy FDE) i profili filamentu (`tray_info_idx`, np. GFG99 i własny
    preset tego samego PETG), które dopasowanie w kolejce traktuje jak jedno. Zadanie
    z wymuszonym kolorem bierze wtedy szpulę w dowolnym kolorze lub profilu z grupy; dotyczy też
    planera produktów, filtra kolejki na karcie drukarki i oceny koloru w oknie druku. To, co
    raportują pliki i drukarki, się nie zmienia. Karta zapisuje się sama po każdej zmianie
    („Zapisywanie…”, a po błędzie „Nie zapisano”), a wpisany kolor musi mieć 3 albo 6 cyfr
    szesnastkowych. Logika: `services/filament_aliases.py`
    (wpięta w `_normalize_color_for_compare` i porównania presetu w `print_scheduler.py`),
    API `/filament-aliases`, jeden wiersz ustawień `filament_aliases`.
    **Drukuj mimo to** nie przechodzi już przez slot z wymuszonym kolorem bez szpuli ani przez
    wydruk, w którym żaden slot nie ma szpuli (drukarka wzięłaby inny kolor albo stanęła z
    0700-8012): Start odpowiada 409 `forced_filament_missing`, a kolejka wstrzymuje takie zadanie
    ponownie (`print_scheduler.print_anyway_blockers`). „Drukuj mimo to” pomija ocenę ilości
    i braku szpuli, a nie to, z którego traya drukuje slot: slot z wymuszonym kolorem, którego
    szpula przeszła do innego traya, dostaje tray dopasowany na nowo (4.12.2026: zadanie na 004
    wstrzymane z `[2]`, zielony PETG w A3; dzień później w A3 był czarny, a zielony w A2, więc
    poszłoby na czarnym). Bez zmian zostaje tray innego materiału wybrany ręcznie w oknie druku,
    pusty tray i puste sloty mapowania. Start ocenia blokady na trayach, które wyśle kolejka,
    i zapisuje je w zadaniu; zadanie wstrzymane przez kolejkę ocenia jak zwykły Start, więc tray,
    w którym leży teraz inny materiał albo kolor, też dostaje nowy
    (`print_scheduler.print_anyway_mapping`),
  - **zawsze wymagaj kolorów z pliku** (Ustawienia → Filament → Kontrola filamentu, domyślnie
    wyłączone): każde oczekujące zadanie, także dodane ręcznie bez „Wymuś dopasowanie koloru”,
    dostaje kolory ze swojego pliku jako wymuszone, zanim kolejka wybierze drukarkę. Bez tego
    zadanie na „dowolną P1S” dopasowywało sam typ i zielony tray poszedł na drukarkę z samym FDE.
    Zadanie idzie więc tylko na drukarkę z tymi kolorami (grupy „te same kolory” się liczą),
    a gdzie żadna ich nie ma, czeka; „Drukuj mimo to” też go nie przepchnie. Slot zmieniony
    ręcznie wymaga wybranego koloru. Profil filamentu (`tray_info_idx`) nie jest wymagany, bo
    pliki jednego modelu mają często inny profil niż szpula w AMS. Każdy wariant zadania dostaje
    kolory ze swojego pliku. Plik czyta się ponownie tylko po zmianie zadania, a zapis ma warunek
    na stare nadpisania, więc edycja z tej samej chwili nie ginie. Logika: `services/file_colors.py`
    i `print_scheduler._force_file_colors` (na początku każdego przebiegu kolejki), ustawienie
    `require_file_colors` (też w `/settings/ui-flags`). Okno druku ostrzega przed dodaniem, gdy
    przy tym ustawieniu wiersz zmapowany na tray innego koloru kazałby zadaniu czekać na tej
    drukarce, i podsuwa „Dowolna <model>”, która trafi na drukarkę z tym kolorem,
  - **kwadracik z kolorem przy każdym hexie**: powody oczekiwania w kolejce („Needs PETG
    #408002”), szczegóły zadania, „Następny w kolejce” na karcie drukarki, oś czasu, notki
    o innym kolorze szpuli, toasty i okna potwierdzeń pokazują przed kodem koloru kwadrat w tym
    kolorze (`utils/colorSquares.tsx`, `components/HexColorText.tsx`). W grupach „te same
    kolory” kolor wybiera się z listy z kwadratami zamiast z `<select>` z samymi hexami, a wpisany
    ręcznie kolor pokazuje kwadrat przed dodaniem,
  - **produkty z części** (osobna pozycja **Produkty** w menu bocznym, pod kolejką; tu będzie
    rosła synchronizacja zamówień): produkt to części z liczbą sztuk na
    produkt (np. pudełko: góra, dół, tray) i płyty, czyli pocięte pliki z biblioteki, każdy dla
    modelu ze swojego pliku i z liczbą sztuk każdej części (podpowiadaną z obiektów w 3MF i nazwy
    pliku); płyta może drukować kilka części, np. cały zestaw 22lr. Części oznaczone „ta sama
    drukarka” (góra i dół) drukują się dla jednego produktu na jednej drukarce, bo każda drukarka
    trochę inaczej drukuje ściany. Część może mieć **czas obróbki po wydruku** (np. 60 min przy
    dole i trayu, gdy tray wkleja się do dołu i schnie godzinę): planer liczy ją dopiero po tym
    czasie (z obu części: klej dopiero po zdjęciu późniejszej z nich, plus godzina), więc takie
    części drukuje wcześniej, a górę w trakcie schnięcia; na jednej drukarce kolejność to dół,
    tray, góra (nie jest to twarda reguła, tylko część kosztu). Produkt może mieć zdjęcie (bez niego pokazuje miniaturę
    pierwszej płyty). **Zamówienie** (ilość, opcjonalny termin) od razu planuje
    wszystkie otwarte zamówienia produktu od nowa (`services/product_planner.py`): brakuje tego,
    czego chcą zamówienia, minus stan, minus to, co się drukuje. Planer układa plan tak, jak
    wykona go kolejka (grupa z najdłuższym czasem druku idzie na drukarkę, która najwcześniej
    skończy paczkę w przeliczeniu na produkt; paczka ma do N produktów, z osobnym N dla części
    parowanych i pozostałych na każdy model, i sprawdzane są wszystkie kombinacje), liczy każdy
    wariant prognozą z godzinami obsady i bierze najtańszy: czas do odbioru każdego zamówienia
    (koniec wydruku przesunięty do zdjęcia płyty), spóźnienie wobec terminu ×4, **koszt płyty**
    w minutach (przycisk Planowanie, domyślnie 15) i nadwyżka (dozwolona, trafia na stan). Dwa
    zamówienia złożone przed startem druku mogą więc dostać większe płyty, a wieczorem drukarka
    bierze jedną większą płytę zamiast czekać do rana.
    **Zaczęty komplet kończy się na swojej drukarce**: dół na stanie albo drukujący się na drukarce
    bez swojej góry dostaje górę na tej drukarce, nawet gdy nowy komplet na innej byłby gotowy
    szybciej. Plan, który zamiast tego drukuje zamówieniu cały nowy komplet gdzie indziej (dół
    zostaje bez pary), wygrywa tylko wtedy, gdy każdy plan kończący komplet spóźnia zamówienia
    względem terminu bardziej (o ponad minutę); nigdy tylko po to, żeby któreś zamówienie było
    gotowe wcześniej (przypadek z 2026-12-20: dół pudełka wydrukowany na jednej drukarce został
    bez góry, bo nowy komplet na innej dla zamówienia bez terminu był gotowy 3 h szybciej). Porzucona sztuka liczy się w koszcie jak nadwyżka,
    a ślad planera ma ją w fakcie `abandoned` (część → sztuki). Gdy produkt ma płytę z kilkoma częściami
    (np. dół, góra i tray razem), każdy wariant jest liczony na trzy sposoby: paczka na
    najtańszych płytach dla swoich części, paczka obejmująca całe produkty (płyta „wszystko” liczy
    się za wszystkie części, a nie jako dół+góra z odpadem) i paczka tylko na płytach z jej
    częściami (tray na drugiej drukarce, góra w trakcie schnięcia). Wygrywa najtańszy; log
    `[PRODUCTS] Planned product …` podaje wybrany sposób, koszt każdego sposobu i płyty z
    drukarkami. Kilka najtańszych wariantów planer potem **poprawia** tym samym kosztem, bo wybór
    płyt nie widzi zegara: zamienia płyty drukarki na inne z co najmniej tymi samymi sztukami
    (jedna większa płyta na noc zamiast trzech małych czekających do rana, mniej płyt, gdy reszta
    byłaby nadwyżką), przestawia płytę w kolejce drukarki (długa płyta paczki pod koniec dnia)
    i przenosi płytę bez części parowanych na inną drukarkę; bierze tylko zmiany, które obniżają
    koszt, z limitem prób. **Czasy z historii i ryzyko** (`services/plate_history.py`): płyta z co
    najmniej 3 udanymi wydrukami tego samego cięcia (szacunek slicera w 1% obecnego) z 90 dni
    planuje się na medianę rzeczywistego czasu z ostatnich 10 (bez wydruków krótszych niż pół
    albo dłuższych niż dwa szacunki, w granicach 0,7–1,5× szacunku). Zadanie w kolejce dostaje
    ten czas, więc prognoza zgadza się z planem, a szacunek slicera zostaje w `plan_info` zadania
    planera, żeby kolejne wydruki dalej się liczyły. Ryzyko nieudanego wydruku, (nieudane + 0,5) /
    (wydruki + 25), najwyżej 50% (zatrzymany w trakcie też jest nieudany), liczy czas i koszt
    płyty 1 + ryzyko razy, więc płyta, która często się nie udaje, przegrywa z pewniejszymi.
    Przełącznik „Czasy i ryzyko z historii wydruków” w Planowanie → Zaawansowane (wiersz
    `product_learn_history`) wyłączony wraca do czasów slicera bez ryzyka. Karta produktu i okno
    „Zaplanowane płyty” pokazują przy płycie czas, którego użył plan, a gdy pochodzi z historii,
    obok szacunek slicera („2h 40m z historii · slicer 2h 10m”; w API `planned_seconds` i
    `learned`). **Przelicz kolejkę** na osi czasu (z potwierdzeniem) liczy od nowa plan wszystkich
    produktów z otwartymi zamówieniami, najpilniejsze pierwsze (`POST /products/replan`). Zadania planera to zwykłe zadania kolejki:
    części parowane są przypięte do drukarki, pozostałe to „Dowolna <model>” z rezerwacją na
    drukarce z planu; obowiązują tagi drukarek, drukarki użytkownika i ręczny start. Plan liczy
    się od nowa przy nowym, zmienionym lub anulowanym zamówieniu, korekcie stanu, „Przelicz plan”
    i nieudanym albo zatrzymanym w trakcie wydruku (tylko takim, który ruszył, najwyżej 3 razy na
    godzinę). Każdy z tych powodów to jeden przebieg (`replan_pass`): wskazane produkty i każdy
    mniej pilny za nimi (po terminach), od najpilniejszego, każdy na pasach bez czekających zadań
    produktów za nim, więc plan dostaje godziny, które daje mu miejsce w kolejce, a te za nim
    liczą się od nowa na tej samej podstawie czasu (produkt z takim samym planem zachowuje swoje
    zadania). Planer liczy w osobnym wątku, żeby MQTT i scheduler nie stały; gdy w tym czasie
    ruszy czekające zadanie produktu, plan liczy się jeszcze raz (do 3 razy). Przy ręcznym starcie
    nowe płyty nie zaczynają się w planie, zanim ktoś będzie na miejscu, tak jak w prognozie.
    Odpowiedź na zmianę mówi też, co przebieg zrobił z produktami, o które nikt nie pytał
    (`also_replanned`: plan zmienił kolejkę, `plan_failed`: plan się nie udał i produkt został
    jak był), a toast to wymienia („Przeliczono też: …”, „Nie udało się zaplanować: …”). Po każdym
    przebiegu backend wysyła komunikat WebSocket `products_replanned` z id produktów, więc inne
    ekrany i urządzenia czytają je od razu, a nie przy następnym odpytaniu.
    Anulowanie czekającego wydruku zamówienia w kolejce lub na osi czasu pyta, co z jego
    częściami: „Wydrukuj ponownie” (plan od razu), „Mam te części” (na stan) albo „Wycofaj
    zamówienie” (wybrane zamówienia, dla których drukuje); potwierdzenie Stop mówi, że plan
    wydrukuje go jeszcze raz. Czekające zadanie,
    które nowy plan też ma (ta sama płyta na tej samej drukarce), zostaje razem ze zmianami
    zrobionymi w kolejce (np. mapowanie filamentu) i na swoim miejscu w kolejce; nowe wchodzą
    przed pierwsze czekające zadanie innego produktu z późniejszym terminem (inaczej na koniec);
    pozostałe czekające znikają, rozpoczęte zostają i liczą się jako w drodze. Zadanie
    przesunięte ręcznie na inną drukarkę (przypięte albo zarezerwowane na osi czasu) plan
    zostawia tam, gdzie jest, i planuje wokół niego; znika dopiero, gdy żadne zamówienie go nie
    potrzebuje. Część parowana przesunięta ręcznie paruje się najpierw na drukarce, na którą ją
    przesunięto (`ProductJob.pairs_here`, `products.settle_moved_pairs`): góra i dół przesunięte
    razem zostają kompletem tam, góra przesunięta na drukarkę drukującą jej dół paruje się z nim, a
    dopiero góra przesunięta sama od swojego dołu paruje się z dołem z innej drukarki (bez dodruku).
    Wcześniej każda przesunięta część parowała się z każdą drukarką, więc 3.12.2026 przy zamówieniu
    priorytetowym dół i góra przesunięte razem z 004 na 005 rozjechały się: dół z 005 dostał nową
    górę na 006 BigBoy, a dół z 003 górę z 005. Decyzja zapada przy każdym planie dla przesuniętych
    zadań, które jeszcze nie skończyły druku, a skończone ją zachowują (stan zabrany już przez
    zrealizowane zamówienia liczy się dalej z tej samej drukarki). Plik płyty wydrukowany
    ręcznie (z biblioteki, z historii, z karty drukarki) jest dołączany do produktu i plan go nie
    usuwa; jego części liczą się na stan i do zamówień tylko przy włączonym ustawieniu „Płyty
    drukowane ręcznie liczą się na stan” (domyślnie wyłączone, włączenie liczy tylko to, co
    wydrukuje się od tej chwili), inaczej karta oznacza je „nie liczy się”, a zamówienia drukują się
    w całości; karta produktu oznacza takie zadania „dodane ręcznie” / „przesunięte ręcznie”. **Filament w planie**
    (`services/product_filament.py`): planer zna typ, kolor i ilość na każdym slocie drukarki
    (status AMS, magazyn: szpule slotów, Spoolman), odejmuje to, co zużyje kolejka przed produktem
    (bieżący wydruk w całości i zadania z prognozy na tej drukarce), i dopasowuje filamenty płyty
    do slotów jak scheduler. Płyta, której filamentu/koloru nie ma na drukarce albo której szpula
    by nie starczyła (sprawdzenie per slot z marginesem; na drukarce, która sumuje szpule — backup
    włączony, a „każdy slot osobno” wyłączone albo tag Tray — liczy się cała pula tego filamentu,
    a płyta zużywa najpierw swój slot, potem resztę puli), rusza dopiero, gdy ktoś jest przy
    drukarkach (godziny obsady), plus czas wymiany (domyślnie 10 min); potem plan liczy pełną
    szpulę 1 kg. **Szpuli nie zakłada się tam, gdzie inna drukarka ma już filament**: drukarka,
    na której ktoś musiałby założyć szpulę (żaden slot nie ma tego typu w tym kolorze), nie
    dostaje paczki, gdy inna drukarka, na którą paczka może iść, drukuje ją całą z tego, co ma
    w AMS — choćby ta skończyła wiele godzin później (wcześniej wystarczyło 10 minut kary, więc
    zielona baza 223 poszła na wolną 001 bez zielonego, zamiast czekać na 004/005 z zielonym).
    Pierwszeństwo mają góra i dół z jednej drukarki: paczka to cały zestaw, więc drukarka „ma
    filament” tylko, gdy ma go na wszystkie płyty zestawu (zestaw nigdy nie rozdziela się, żeby
    uniknąć założenia szpuli), a drukarka, na której leżą już części zestawu (wieko do
    wydrukowanej tam bazy), dalej go kończy, także z założeniem szpuli. Wymiana kończącej się
    szpuli tego samego koloru to nie założenie i liczy się jak dotąd. Drukarka o nieznanym stanie
    AMS nie blokuje innych. Poprawianie planu (`_improve`) nie przenosi płyt na drukarkę, której
    trzeba by założyć szpulę. Ślad planera ma przy płycie `no_load_on` (drukarki pominięte
    z tego powodu), w „Dlaczego?”: „nie na 001: tam trzeba by założyć szpulę, ta ma filament”;
    preferowana drukarka pominięta tak samo ma `overruled_filament`. Logika:
    `product_planner._build` (wybór drukarki paczki) i `_improve` (`needless_loads`). Zadania w kolejce czekające na filament, który ktoś musi założyć, też zajmują pas
    w planie od chwili, gdy ktoś będzie na miejscu, plus czas wymiany, więc nowe płyty idą za nimi
    (oś czasu dalej wypisuje je osobno; prognoza gotowości zamówień i okno „Zaplanowane płyty”
    liczą je jak planer). Zadania planera dostają „wymuś kolor” z pliku (do wyłączenia w Planowaniu), żeby
    scheduler nie drukował w innym kolorze, niż plan zakładał. **Preferowana drukarka**: okno
    „Zaplanowane płyty” (potwierdzenie po „Drukuj” zamówienia z Base i przycisk **Płyty** przy
    zamówieniu w produkcji) ma drukarkę, godziny i filament (ile zostanie, ostrzeżenie o
    wymianie) każdej płyty i wybór „Automatycznie” / drukarka tego modelu. Preferencja jest
    zapisana przy zadaniu planera (`preferred_printer_id`), przechodzi na płytę, którą kolejny plan
    drukuje w jej miejsce (ten sam plik albo płyta tego modelu z tymi samymi częściami), i znika,
    gdy druk ruszy. To szturchnięcie, nie przypięcie: inna drukarka wygrywa tylko, gdy skończy
    wcześniej o więcej niż większe z dwóch, 30 min albo 25% czasu druku płyty (Planowanie), albo
    gdy preferowana musiałaby wymieniać szpulę, a inna nie; okno mówi wtedy dlaczego. Przy
    częściach parowanych preferencja jednej płyty przenosi cały komplet. **Przeniesienie płyty na
    dowolną drukarkę** (`services/plate_move.py`, `GET/POST /products/queue-items/{id}/move-options`,
    `…/move`): czekającą płytę planera można przenieść na każdą drukarkę, także innego modelu;
    części, które drukuje, idą tam na płytach modelu tej drukarki (najmniej płyt, potem najmniej
    sztuk ponad potrzebę, potem najkrócej), przypięte i „przesunięte ręcznie”, więc kolejne plany je
    zostawiają i układają resztę wokół nich (np. góra H2S z 006 na 003 staje się płytą górną P1S).
    Część parowana zabiera czekające płyty swojego kompletu z tej samej drukarki (dół z górą); dół,
    który już się drukuje albo wydrukował, zostaje. Arkusz „Przenieś płytę” (`PlateMoveSheet`) pokazuje
    każdą drukarkę z płytami, które by tam wydrukowały, albo powodem odmowy (jest tu, wyłączona, brak
    modelu, brak płyty tego modelu z tymi częściami, tagi drukarki, odmowa bramki modelu), a wybrana
    mówi, co się zmieni: inne płyty, **rozbicie na więcej płyt** (np. płyta „komplet” H2S na trzy
    płyty P1S, także mieszana płyta kilku produktów), sztuki ponad potrzebę (na stan), czy część
    parowana tworzy komplet na tej drukarce, czy sparuje się z częścią z innej (ściany mogą się
    różnić), i że drukarka jest niepołączona. Otwiera się z „Przenieś na inną drukarkę…” w
    szczegółach zadania na osi czasu (dla płyt planera zamiast przypinania; płyta dodana ręcznie
    dalej się przypina), w oknie „Zaplanowane płyty” i przez upuszczenie płyty planera na torze, na
    który plan by jej nie wpuścił (przypięta gdzie indziej, inny model): tor mówi „Upuść, by
    przenieść tu płytę”, a tor bez płyty dla jej części dalej odmawia z powodem. **Nigdy plik na
    drukarce innego modelu**: brane są tylko płyty modelu tej drukarki, każdą przed zapisem sprawdza
    bramka modelu (400, nic się nie zmienia), a zapis i tak przechodzi przez `before_flush`. Po
    przeniesieniu produkt planuje się od nowa (nieprzesunięte płyty mogą się przy tym przestawić),
    a ślad decyzji ma `planner.job MOVED [user_move]` z drukarką źródłową i zastąpionymi zadaniami.
    **Rozbicie płyty** (`services/plate_split.py`, `GET/POST /products/queue-items/{id}/split-options`,
    `…/split`): czekającą płytę planera, która drukuje więcej niż jedną sztukę (dwie góry, górę z
    dołem, pudełko z trayem, części dwóch produktów na płycie mieszanej), można wydrukować na kilku
    mniejszych płytach tego samego modelu. Arkusz „Rozbij płytę” (`PlateSplitSheet`) pokazuje sposoby
    z płyt rodziny produktu: dwie płyty albo więcej, z których żadnej nie da się pominąć, najpierw bez
    sztuk ponad potrzebę, potem najmniej płyt, potem najkrótsze (płyta może się powtórzyć: dwie góry
    to dwa razy płyta z jedną górą). Każda nowa płyta dostaje drukarkę, domyślnie tę, na której jest
    płyta teraz (gdy tagi ją tam wpuszczają), do wyboru każdą włączoną tego samego modelu, którą
    przepuszczą tagi i bramka modelu. Arkusz ostrzega, gdy góra i dół z tej płyty trafią na różne
    drukarki (ścianki mogą się różnić), gdy drukarka jest niepołączona i gdy sposób drukuje sztuki ponad
    potrzebę; podaje łączny czas wobec obecnego. Nowe zadania są przypięte i mają
    `ProductJob.split_by_hand`: kolejne plany zostawiają je jak przesunięte ręcznie, dopóki zamówienia ich
    potrzebują (planer drukuje na jak najmniejszej liczbie płyt, więc bez tego scaliłby je z powrotem),
    a płyta postawiona na innej drukarce niż planowa liczy się też jako przeniesiona (`pairs_here`).
    Otwiera się z „Rozbij na mniejsze płyty…” w szczegółach płyty planera na osi czasu (a gdy brak
    mniejszych płyt, szczegóły mówią to wprost: dodaj do produktu płyty z mniejszą liczbą części) i w
    oknie „Zaplanowane płyty” przy płycie z więcej niż jedną sztuką; rozbita płyta ma tam napis „Rozbita
    ręcznie” i nie przyjmuje preferowanej drukarki. Na drukarkę innego modelu rozbitą płytę przenosi
    się potem „Przenieś na inną drukarkę…”. Ślad decyzji: `planner.job SPLIT [user_split]` z
    zastąpionym zadaniem i drukarką. **Płyta produktu dodana ręcznie** (plik płyty z biblioteki albo
    historii, np. góry H2S ×2 wrzucone na 006) też się przenosi i rozbija: szczegóły zadania na osi
    czasu pytają o to przy każdym czekającym zadaniu z pliku, a zadanie jeszcze niepowiązane z
    produktem jest wiązane na miejscu (`plate_move.product_job`, jak zrobiłby to następny plan). Nowe
    płyty zostają „dodane ręcznie” (`by_hand`, `counted` jak było): plany ich nie ruszają, nawet bez
    zamówienia; taka płyta przenosi się sama (nie zabiera płyt planu) i dalej da się ją przypiąć albo
    odpiąć. **Przypisanie płyty do zamówienia** (`services/plate_order.py`, `GET/PUT
    /products/queue-items/{id}/order-options`, `…/order`): do jakich zamówień trafiają sztuki z płyt,
    liczy się na bieżąco (najpierw stan, potem płyty w kolejności druku, zamówienia wg priorytetu i
    terminu). Pole „Zamówienie” w szczegółach płyty na osi czasu i przy płycie w oknie „Zaplanowane
    płyty” pozwala wybrać jedno z otwartych zamówień jej produktu (albo „Automatycznie”) dla płyty
    czekającej albo drukowanej, planu albo dodanej ręcznie. `ProductJob.for_order_id`: sztuki tej płyty
    idą najpierw do tego zamówienia, gdziekolwiek rozdziela się sztuki (`planner.allocate` z
    `reserved`, `serve_in_order` z `pins`: etykiety zamówień, zamykanie zamówień, udział zamówień w
    stanie, Base sync), także po wydruku, dopóki zamówienie jest otwarte; co mu zbywa, idzie dalej
    jak zwykle, a pozostałe płyty dzielą się między resztę zamówień (płyta zabrana zamówieniu A dla B:
    płyty B drukują dla A). Plan drukuje tyle samo co przedtem, a przypisaną płytę zostawia jak
    przesuniętą ręcznie; szacunki gotowości zamówień liczą rozdział bez przypisań. Płyta dodana ręcznie,
    która się nie liczy (`hand_prints_count` wyłączone), po przypisaniu się liczy, a odpięta liczy się
    jak wydruki ręczne. Rozbicie, przeniesienie i ponowny wydruk po kontroli zachowują przypisanie;
    przypisana płyta nie przyjmuje preferowanej drukarki. Ślad decyzji: `planner.job ASSIGNED
    [user_order]` / `[user_order_off]`.
    Przy włączonym „najkrótsze najpierw”
    strona ostrzega, że kolejka może nie trzymać kolejności z planu. **Stan części** jest liczony
    na drukarkę (zakończone zadania + korekty − to, co zabrały zrealizowane zamówienia);
    zamówienia biorą z niego po kolei (termin, potem kolejność), a zamówienie z kompletem części
    samo się zamyka. **Co zamówienie już ma** (`ProductOrder.kept`, „what an order has” w
    `services/products.py`): późniejsze zamówienie nie zabiera wcześniejszemu części, które ono już
    ma, czyli wydrukowanych dla niego, oznaczonych „Mam już” i drukujących się dla niego teraz;
    dostaje nowe płyty, a te dalej idą według terminów. Zapis powstaje tuż przed każdym nowym
    zamówieniem produktu (`shelve_free`) i przy każdym planie (`settle_kept`). Liczy się wszędzie,
    gdzie zamówienia dzielą części (`stock_reservations`, `job_reservations`, etykiety przez
    `kept_by_job`, prognoza gotowości), a zamówieniu, któremu brakuje kompletu, nikt tych części nie
    zabiera. Wyjątki ustala plan: bierze je zamówienie z priorytetem oraz takie, które bez nich nie
    zdąży na termin, a z nimi będzie gotowe wcześniej (`kept_takers`; w śladzie `takes_kept`
    i `took` przy zamówieniu w `planner.plan`). Plan drukuje je wtedy od nowa dla tamtego
    zamówienia, a okno „Zaplanowane płyty” (też potwierdzenie „Drukuj”) pokazuje, komu i co
    zabrano oraz co drukuje się teraz dla tamtych (`GET /base-sync/orders/{id}/taken`,
    `GET /products/orders/{id}/taken`). „Anuluj druk” oddaje zabrane części. Bez tego 19.12.2026
    zamówienie z Allegro (termin za dwa dni) zabrało starszemu zamówieniu ze sklepu (bez terminu)
    gotowy Bottom, Traye i drukujący się Top, więc okno pokazało jedną płytę, a zamówienie ze sklepu
    czekało na nowy komplet.
    **Półka** (`custom_product_shelf`, „the shelf” w `services/products.py`):
    zamówienie samo bierze ze stanu tylko to, co plan wydrukował dla otwartych zamówień, i to, co
    ktoś oznaczył dla niego jako „Mam już”; reszta stanu leży na półce i nic nie bierze jej samo
    (bez ustawienia). Na półkę trafia: to, czego żadne otwarte zamówienie nie liczy, tuż przed
    każdym nowym zamówieniem produktu (z Base albo ręcznym), korekta stanu na produkcie (ujemna
    zdejmuje najpierw z półki, przeniesienie na inną drukarkę przenosi też półkę) i gotowe pudełka
    wycofanego lub anulowanego zamówienia (wysłane ponownie, np. „Cofnij”, bierze swoje z
    powrotem). Panel „Części” podpowiada „na półce: N · użyj”; „Mam już” zdejmuje najpierw z półki,
    reszta to sztuki spoza Bambuddy, a cofnięcie oddaje na półkę to, co z niej wzięło. W produkcji
    „Mam już” to wszystko, co liczy się dla zamówienia, także wydrukowane: można to zmniejszyć do
    zera (najpierw oddaje oznaczenia, potem sztuki idą na półkę, zrealizowane zamówienie produktu
    otwiera się znowu, plan dodrukowuje), a „Zastosuj” wysyła tylko różnicę wobec tego, co było na
    ekranie (`had`), więc wydrukowane w międzyczasie zostaje. Wadliwa sztuka z kontroli obniża
    najpierw to, co liczą zamówienia (zamknięte otwiera się znowu); półkę tylko, gdy żadne nie może.
    Karta produktu pokazuje przy stanie, ile z tego leży na półce. „Mam już cały produkt” (sztuki
    wstrzymane) z półką się nie łączy. Góra bez dołu (np. po nieudanym dole) nie przepada: brakujący dół idzie na
    tę samą drukarkę. Świadomy rozjazd (góra z jednej drukarki, dół z innej) to **przeniesienie**
    sztuk na drukarkę w korekcie stanu. Sztuki bez drukarki (korekta bez drukarki, „mam już
    górę”) łączą się w komplet z sztukami z dowolnej drukarki. **Kontrola jakości**: przy
    „Płyta zdjęta” na karcie drukarki pada pytanie o płytę, która na niej leży (wadliwe na część
    jednym tapnięciem, „Sprawdzę później”, gdy płyta jeszcze stygnie, co przy świeżej płycie jest
    główną odpowiedzią, albo „Anuluj”, który płyty nie zdejmuje); karta drukarki i menu mają
    licznik „do sprawdzenia”, zakładka „Do sprawdzenia” na stronie Zamówienia zbiera wszystko (filtr po drukarce,
    sprawdzone z 7 dni do poprawienia, „Cofnij” po zapisie; gdy pasek boczny jest wysuwany
    (poniżej 1144 px), licznik jest też na przycisku menu). Niesprawdzone liczą się jako dobre;
    wadliwe wypadają ze stanu i planer dodrukowuje je od razu, a zamówienie zamknięte z taką
    sztuką otwiera się znowu, także gdy na tej drukarce leży ta sama część wydrukowana ręcznie,
    która się nie liczy (nie zastępuje wadliwej; wcześniej zastępowała i zamówienie zostawało
    „gotowe”). Płyta wydrukowana ręcznie (bez zamówienia, które by ją dodrukowało)
    ma przy wadliwych wybór „Wydrukować płytę ponownie?”: nie / na koniec kolejki / jak
    najszybciej (pierwsza w kolejce, tam gdzie szła wtedy); „Cofnij” albo poprawka na „wszystko
    OK” zdejmuje z kolejki taki dodruk, który jeszcze nie ruszył. Ocena trafia też jako werdykt do archiwum (upstreamowe pytanie o
    wynik jest dla zadań planera wyłączone). Na ekranach dotykowych przyciski mają 44 px, liczby
    wybiera się segmentami 0–3 albo − n +, a okna (także kontroli jakości) są na telefonie dolnymi
    panelami, od 640 px oknami na środku. Widok pokazuje zamówienia z postępem i prognozą
    gotowości (zamówienie bez prognozy mówi dlaczego: żadna drukarka nie może teraz wziąć jego
    płyt, jego płyty są wstrzymane w kolejce albo nic z niego nie czeka; w API
    `no_estimate_reason` = `no_printer` / `held` / `nothing_queued`), plakietkę „po terminie”,
    zadania w kolejce (identyczne płyty zgrupowane, „2 płyty · 1× Dół”, a wiersz prowadzi do
    zadania na osi czasu), stan części z korektą i braki, których nie ma w kolejce (np. ręcznie
    usunięte zadanie). Zamówienie z Base jest na stronie Produktów tylko do odczytu i prowadzi do
    swojego zamówienia: ilości i anulowania API odmawia (409), termin i notatki można zmienić.
    Produkt może mieć kilka płyt z jednego wieloplatowego pliku (każda płyta osobno). Zamówienie
    wpisane ręcznie ma w kolejce etykietę „#15” (albo swoją notatkę), a tytuł na najechanie i lista
    po dotknięciu mówią, co to jest: numer, produkt z ilością, notatka; dotknięcie prowadzi do zakładki
    „Ręczne” na stronie Zamówienia (`/orders?manual=15`, `GET /products/orders`): wszystkie
    zamówienia ręczne wszystkich produktów z postępem części, terminem, prognozą, drukarką, która
    drukuje teraz, i płytami w kolejce (to samo okno „Płyty” co przy Base); tam też „Nowe zamówienie”
    z wyborem produktu, zmiana i anulowanie. Numer „#15” jest też przy zamówieniu w panelu produktu.
    **Druk na stan** (`services/stock_orders.py`, `routes/stock_orders.py`, zakładka „Na stan”,
    `/orders?stock=3`, `/stock-orders`): lista produktów z ilościami (np. 200 pudełek) drukowana
    wtedy, gdy drukarki nie mają nic dla klientów. To osobna księga, nie zamówienie produktu
    (`StockOrder` z liniami; zadanie ma `ProductJob.stock_order_id`): plany, podział sztuk i
    prognozy zamówień jej nie widzą (`products.ledger`), więc zamówienie na to samo pudełko dostaje
    własne płyty. Płyty na stan czekają zawsze za resztą kolejki: plan wstawia płyty zamówień przed
    nie, a scheduler na początku każdego przebiegu cofa je za zadania dodane później (`settle_queue`;
    prognoza układa je tak samo). Przesunięta ręcznie wyżej zostaje na miejscu
    (`ProductJob.stock_moved_up`); trwającego wydruku nic nie przerywa. W kolejce czekają po 3
    płyty na drukarkę (`PER_PRINTER`), kolejne dochodzą co minutę sprawdzanym uzupełnieniem
    (`top_up`), gdy któraś drukarka ma ich mniej niż 2: planer produktów planuje następne 12 sztuk
    za całą kolejką, a wchodzi tylko tyle płyt, ile jest miejsca (200 pudełek naraz dawało 564
    zadania i 28 s liczenia). Produkty idą po kolei z listy; drukarka bez filamentu na pierwszy
    bierze następny, na który go ma. Dobre sztuki trafiają na półkę (`stored_shelf` liczy je z
    zadań, więc sztuka uznana za wadliwą schodzi z półki sama i zamówienie na stan drukuje ją
    ponownie). Trzy nieudane płyty produktu w godzinę wstrzymują go na godzinę. Anulowanie takiej
    płyty w kolejce pyta: tylko ten wydruk czy całe zamówienie na stan. Płytę na stan można
    przypisać do zamówienia klienta: wychodzi wtedy ze stanu, a na stan drukuje się inna.
    Zamówienia mają pola `external_source`/`external_ref` na przyszłe zamówienia ze
    sklepu. **Zamówienia z Base** (base.com, osobna strona „Zamówienia” w pasku bocznym, zaraz
    po Produktach, z zakładkami „Z Base”, „Ręczne”, „Na stan” i „Do sprawdzenia”; licznik do sprawdzenia
    jest przy niej, a stare linki `/products?tab=base|qc` prowadzą tam,
    `services/base_sync.py`): co kilka minut Bambuddy czyta zamówienia z wybranych statusów
    (np. „Przyjęte do realizacji” i „DZIŚ / Jutro / Pojutrze / 3+ Dni”) i wybranych źródeł, potwierdzone od ustawionej daty (domyślnie
    od chwili konfiguracji, żeby nie wpadły zamówienia zrobione wcześniej), tylko do odczytu, bez danych kupującego
    (numer, źródło, data i pozycje). Pozycje łączy z produktami po SKU (produkt może mieć kilka
    SKU i zestawy, np. 3 sztuki na SKU; SKU „nie drukujemy” jest pomijane; nieprzypisane są
    wypisane do przypisania jednym kliknięciem). Nowe zamówienie czeka na „Drukuj” (albo od razu
    idzie do produkcji, jeśli tak ustawiono). Czekające i w produkcji są na jednej liście „Do
    zrobienia” (`state=open`, licznik `open`; wysłane do druku zostaje tam, gdzie było, zamiast
    przejść do innej zakładki), w kolejności realizacji, w sekcjach:
    „Priorytet” (patrz niżej), Allegro po terminie wysyłki (dziś, jutro, pojutrze, za 3+ dni), potem sklep od najstarszego.
    Zamówienie w produkcji (także wysłane w części) ma inny kolor: niebieski pasek z lewej i
    niebieskie tło, oraz plakietkę „Drukuje się na <drukarka>” z pulsującą kropką, „Zaplanowane”
    albo „W produkcji”. Filtry: „Do zrobienia”, „Gotowe”, „Pominięte”, „Anulowane”, „Wszystkie”
    (zapamiętane dawne „Czekają” i „W produkcji” otwierają „Do zrobienia”; API przyjmuje dalej
    `state=new` i `state=accepted`), źródło (Allegro / Sklep) z licznikami i wyszukiwarka (nick, numer, SKU).
    **Priorytet**: przełącznik przy wierszu (czekające i w produkcji), na górze okna „Płyty”, które
    otwiera „Drukuj”, przy zamówieniu ręcznym i w „Nowe zamówienie” (`PUT /base-sync/orders/{id}/priority`,
    `PUT /products/orders/{id}/priority`, też `priority` w `accept`). Zamówienie z priorytetem ma
    czerwoną plakietkę z płomieniem i sekcję „Priorytet” nad wszystkimi, a jego płyty idą na początek
    kolejki druku przed płyty każdego innego zamówienia, bez względu na źródło i termin: bierze
    pierwsze części ze stanu i z drukarek, jego produkt planuje się pierwszy, a nowe i zachowane
    zadania planera stają przed zadaniami planera innych zamówień (kilka priorytetowych: najbliższy
    termin, potem najstarsze). Trwający wydruk nie jest przerywany, a zadania dodane albo przeniesione
    ręcznie zostają na swoich miejscach. Na czekającym zamówieniu priorytet czeka do wysłania; zdjęty
    oddaje zadaniom miejsca według terminu. „Dlaczego?” pisze wtedy „zamówienie z priorytetem: na
    początek kolejki”, a etykieta zamówienia w kolejce ma płomień.
    Wiersz (od 1280 px tabela, węziej karta) ma termin, znak źródła, nick kupującego z Allegro
    albo numer ze sklepu (numer z Base obok), pozycje z miniaturami i postęp części w produkcji.
    **„Drukuj” trzeba potwierdzić** (`services/print_confirm.py`): zamówienie od razu trafia do
    planu, a okno „Zaplanowane płyty” pokazuje, gdzie i kiedy wydrukuje się każda płyta, z wyborem
    „Automatycznie” / drukarka, ale nic się nie drukuje, dopóki nie stuknie się „Potwierdź druk”.
    „Anuluj”, X, stuknięcie obok okna, Escape i gest Wstecz cofają wszystko: zamówienie czeka jak
    wcześniej (ze szkicem „Mam już” i pozycjami wysłanymi wcześniej), a jego płyty znikają z
    kolejki. Do potwierdzenia jego zadania czekają w kolejce na Start z powodem „Czeka na
    potwierdzenie druku zamówienia” i scheduler ich nie wysyła, także po ręcznym Starcie (sprawdza
    to jeszcze raz tuż przed wysyłką); plan, który przelicza się z innego powodu, ich nie puszcza;
    oś czasu stawia je tam, gdzie ma je plan, ale nigdy jako to, co drukarka weźmie po opróżnieniu
    płyty. Niepotwierdzone (zamknięta karta, zablokowany telefon) samo wraca do stanu sprzed druku
    po 15 minutach, a do tego czasu jest na liście czekających z plakietką „Czeka na potwierdzenie
    druku” i przyciskami „Dokończ” / „Anuluj druk”. Gdy nie ma czego drukować (wszystko z półki),
    zamówienie od razu jest gotowe, bez okna (z „Cofnij”). Zamówienie z kilkoma pozycjami do druku ma też „Drukuj”
    przy każdej pozycji: wysyła tylko ją, pociętą czy nie (niepocięta czeka i rusza sama, gdy
    produkt dostanie płyty; bez produktu, gdy SKU zostanie przypisane), a reszta czeka na swoje.
    Takie zamówienie ma kolor i plakietkę zamówienia w produkcji, do tego plakietkę „w produkcji
    1 z 3” i „Drukuj pozostałe” (z tym samym potwierdzeniem; „Anuluj” cofa tylko ten druk). Pod każdą wysłaną pozycją jest etap według
    planera: drukuje się (drukarka, do kiedy), zaplanowany (drukarka, start), wydrukowany,
    niepocięty albo nic w kolejce, z „gotowe ok.” i plakietką „po terminie”; „Części” rozwija
    panel: ile sztuk drukować (reszta zostaje niedrukowana też przy zmianach w Base) i co jest z półki. Na zamówieniu czekającym
    to szkic („mam już dół”) zapisywany sam, po jednym zapisie naraz, a „Drukuj” i „Drukuj
    resztę” wysyłają to, co widać na ekranie (także niezapisaną zmianę); w produkcji każda zmiana
    przelicza plan, więc czeka na „Zastosuj”, a „Cofnij” działa przez API także po zamknięciu
    panelu. Gdy zamówienie zmieni się w Base pod niezapisaną zmianą, panel mówi to („Wczytaj
    ponownie”) zamiast ją nadpisać. Zapisy jednego zamówienia z Base serwer wykonuje po kolei
    (`base_sync.order_lock`), więc dwa nie wstawią części dwa razy. „Wycofaj z produkcji” najpierw mówi, co się stanie (które
    wydruki znikną z kolejki, co wejdzie w zamian dla zamówień ze wspólnej płyty, co się dokończy,
    co zostanie na stanie), przy gotowym pyta, czy pudełka wracają na stan, a po wycofaniu ma
    „Cofnij”. Zamówienie anulowane w Base, zanim wyszło, oddaje gotowe pudełka na stan. Zamówienie w
    produkcji, któremu brakuje wydruku w kolejce (usunięty, anulowany, drukarka go nie przyjęła),
    pokazuje „Brak w kolejce: …” i przycisk „Wyślij ponownie”. Wydruki w kolejce,
    na osi czasu i na karcie drukarki mają etykietę zamówienia (nick albo numer, „+N” dla kilku,
    „na stan”), z numerem z Base po najechaniu i przejściem do zamówienia; potem daje
    zamówienia produktów i przelicza plan;
    póki jest w tych statusach, zmiany pozycji w Base idą za nim; wyjęte z tych statusów
    (spakowane: „do wysłania”, „wysłane”) nic więcej nie drukuje, bierze, co jest dla niego na
    stanie, i idzie do „Gotowe” pod „Spakowane”, a anulowane anuluje otwarte. Nagłówek sekcji
    podaje, ile zamówień jest po terminie, a wiersz ma plakietkę „po terminie”. Termin to termin wysyłki z platformy (Allegro), czytany z
    danych transakcji w Base raz na zamówienie; bez niego dni robocze od potwierdzenia. Token Base jest zapisywany tylko do zapisu. Całość jest dostępna przez API, także zdjęcie i płyty hurtem z folderu (zgadywane z
    nazw plików, z dodatkowymi słowami na część): [PRODUCTS_API.md](PRODUCTS_API.md). Logika:
    `services/products.py`, API `/products`; zadania śledzi odświeżanie batchy w
    `services/print_batch.py`,
  - **okna dialogowe forka**: jeden stos okien (`utils/modalStack.ts`,
    `hooks/useModalBehavior.ts`): Escape zamyka tylko okno na wierzchu, a Escape w otwartym
    wyborze daty lub godziny zostawia temu wyborowi. Okno z niezapisanymi zmianami pyta przed
    ich odrzuceniem („Odrzucić zmiany?”), okna z trwającym zapytaniem nie da się zamknąć, żeby
    wynik nie przepadł; fokus wchodzi do okna, Tab zostaje w nim, a po zamknięciu fokus wraca
    tam, skąd okno otwarto. Na telefonie (poniżej 640 px) okna forka są dolnymi panelami, które
    zamyka też systemowe Wstecz; od 640 px to okna na środku,
  - **dotyk i układ**: przycisk ma co najmniej 44 px na każdym urządzeniu dotykowym przy
    każdej szerokości (rozpoznawanym po wskaźniku, `any-pointer-coarse`, a nie po szerokości;
    w `px`, bo główny rozmiar czcionki 14,4 px zrobiłby z `2.75rem` 40 px). Przyklejone paski
    przyklejają się do okna, pod stałym nagłówkiem (`--app-top`),
  - **język**: polskie (i rosyjskie, ukraińskie) formy liczby mnogiej są kompletne (1 płyta,
    2 płyty, 5 płyt), a `npm run check:i18n` tego pilnuje. Błędy endpointów forka i powody
    oczekiwania w kolejce przychodzą z API po angielsku, a frontend tłumaczy je przez
    `frontend/src/api/serverMessages.json` (tekst albo wzorzec → klucz) i
    `frontend/src/i18n/serverMessages/` (pl, en); nowy lub zmieniony błąd forka potrzebuje wpisu w
    tabeli i tekstu pl i en, inaczej nie przejdzie test backendu `test_server_messages_table.py`,
  - **ślad decyzji kolejki** (`services/decision_trace.py`, tabela `custom_decision_traces`):
    każdy przebieg kolejki zapisuje, co zrobił z każdym zadaniem (`queue.select`: wybrana
    drukarka albo powód czekania) i **każdą drukarkę, którą rozważył**, z werdyktem i kodem
    powodu (drukuje i ile zostało, stół niepotwierdzony, zajęta w tym przebiegu przez zadanie #N,
    offline, brak filamentu, zła dysza, tagi, rezerwacja na inną, poza lokalizacją, „dalej w
    kolejności”), do tego dobór traya AMS dla każdego slotu z alternatywami (`ams.mapping`),
    kontrolę filamentu slot po slocie z gramami (`filament.deficit`), odczyt modelu z pliku przed
    wysłaniem (`guard.model`) i wynik wysyłki (`dispatch.result`: wysłano, błąd, odmowa uploadu,
    watchdog). Wiersz powstaje tylko, gdy decyzja się zmienia (odcisk bez liczb, które rosną co
    przebieg); ta sama decyzja tylko podbija `repeat_count` i `last_seen_at`, więc zadanie
    czekające godzinami to jeden wiersz. Identyfikator przebiegu (`q-xxxxxx`) jest też trace id
    linii `bambuddy.log` z tego przebiegu i z uploadów, które uruchomił. Wiersze trzyma 30 dni.
    Rejestrowanie niczego nie zmienia w decyzjach (test porównuje przebieg z zapisem i bez) i
    nie zatrzyma kolejki (każdy błąd jest połykany, zapis raz na przebieg we własnej sesji).
    Odczyt (uprawnienie `system:read`, klucz API z „odczyt statusu”):
    `GET /api/v1/decisions?queue_item_id=&printer_id=&kind=&pass_id=&since=&format=text`,
    `GET /api/v1/decisions/explain/queue-item/{id}` (oś czasu zadania tekstem) i
    `GET /api/v1/decisions/explain/printer/{id}?hours=24`; ostatnia doba trafia też do paczki
    wsparcia (`decision-trace.txt`, z nazwami ocenzurowanymi jak w logu). Każdy wiersz ma
    `code_version` (wersja + commit, a w obrazie bez gita skrót `print_scheduler.py`).
    Planer produktów zapisuje każdy plan (`planner.plan`: płyty z drukarką, godzinami i powodem
    wyboru drukarki — pierwsza wolna w planie, preferowana albo preferowana przegrana, bo inna
    skończy wcześniej, wymaga zmiany szpuli lub nie może drukować — oraz koszt każdego sposobu
    pakowania, drukarki z godziną zwolnienia, zamówienia z godziną odbioru i godziny obsady: kiedy
    ktoś będzie i kiedy zdejmie płytę), a każde zadanie planu ma własny wiersz (`planner.job`), od
    którego zaczyna się jego oś czasu; przebieg planowania ma jeden identyfikator (`p-xxxxxx`), a
    plan, który się nie udał, zostawia tylko wiersz o błędzie. Decyzja o zadaniu z rezerwacją mówi,
    czy rezerwacja w tym przebiegu obowiązuje i dlaczego nie (drukarka offline bez gniazdka, inny
    model, inna lokalizacja, poza drukarkami zadania), a przy rezerwacji planera margines, czas do
    końca wydruku i czy może ustąpić. Do tego wstępne grzanie (`heat.preheat`: pominięte z powodem,
    cele temperatur, osiągnięte albo limit czasu, przerwane), utrzymanie ciepłego stołu
    (`heat.keep_warm`), automatyczne suszenie dla każdego AMS z suszarką (`drying.auto`: wilgotność
    wobec progu, przerwa po cyklu, wstrzymanie, czekanie na utrzymującą się wilgotność, start z
    temperaturą i czasem; drukarki bez suszarki nic nie zapisują), włączanie drukarki gniazdkiem
    dla zadania „Dowolna” (`power.wake`: każda wyłączona drukarka z powodem, dlaczego nie ją) i
    zaplanowane wyłączenie po zadaniu (`power.off`). W szczegółach zadania na osi czasu jest
    **„Dlaczego?”**: zwinięte, dopóki ktoś nie kliknie, potem pokazuje decyzje o zadaniu od
    najnowszej, każdą z rozważonymi drukarkami (albo slotami) i powodami, po polsku albo
    angielsku (teksty w `i18n/serverMessages`, inne języki biorą angielski), na telefonie też,
  - **drukarka, na którą kolejka nie może wysłać pliku, widać ją od razu** (8.12.2026 usługa
    plików 006 BigBoy przyjmowała połączenie i nic nie odpowiadała; kolejka ponawiała co godzinę
    przez kilka godzin, a mówił o tym tylko wiersz w kolejce): karta drukarki ma czerwoną albo
    bursztynową ramkę i pasek z przyczyną (usługa plików nie odpowiada, karta SD, kod dostępu,
    brak sesji, TLS), radą (restart / karta / kod / samo minie), od kiedy, ile prób, kiedy
    następna, ile zadań czeka, linkiem „Dlaczego?” do pierwszego z nich i przyciskiem **„Ponów
    teraz”** (uprawnienie `printers:control`; kończy przerwę jak ponowne połączenie drukarki,
    następny przebieg kolejki próbuje od razu, seria i jej powiadomienie zostają; samo ponowne
    połączenie, np. po restarcie, od 1.4.0 (#3790) zaczyna serię od nowa: liczbę prób, „od kiedy”
    i przypomnienie, a wysłane już powiadomienie zostaje). Czerwona, gdy
    trzeba coś zrobić od razu (karta, kod, sesje) albo seria trwa 30 min; wtedy idzie też jedno
    przypomnienie „Zadanie czeka” z „zrestartuj drukarkę”. Pasek na górze ma „N zablokowana
    kolejka” (klik filtruje drukarki; filtr „Zablokowana kolejka” sam wraca na wszystkie, gdy nic
    nie jest zablokowane), szczegóły zadania mają ten sam pasek, wiersz kolejki godzinę następnej
    próby, a oś czasu „Kolejka zablokowana” pod nazwą drukarki. Przekroczenie czasu ma w kolejce
    własny powód („usługa plików nie odpowiada — jeśli to nie minie, uruchom drukarkę ponownie”).
    Stan serii jest w pamięci schedulera (bez zmian w bazie); `GET /api/v1/queue-blocks` (odczyt
    drukarek) łączy go z zadaniami, `POST /api/v1/queue-blocks/{id}/retry` ponawia, a ślad decyzji
    zapisuje to jako `dispatch.result retry_asked [user_retry]` (`services/queue_blocks.py`),
  - workflowy forka i ten plik.
- **Obraz Dockera**: `ghcr.io/mteden-dev/bambuddy`, tylko `linux/arm64` (Raspberry Pi):
  - `:custom` – zawsze najnowszy build,
  - `:<wersja>-custom`, np. `:1.3.1-custom`,
  - `:<wersja>-custom-<sha>` – konkretny build, do przypięcia lub cofnięcia.

Branch `custom` bazuje na **wydaniach** (`main` / tagi `vX.Y.Z`), nie na `dev`.
Dzięki temu baza danych dostaje tylko migracje z wydanych wersji i zawsze można
wrócić na oficjalny obraz tej samej lub nowszej wersji. Poprawki dokładają do
bazy wiersze w tabeli ustawień (`hidden_filament_presets`,
`hide_builtin_filament_presets`, `ams_color_palette`, `slicer_inbox_folder_id`,
`slicer_inbox_manual_start`, `printer_tags`, `filament_check_per_slot`,
`filament_check_margin_pct`, `queue_staffed_hours`, `product_plate_cost_minutes`, `base_sync`,
`base_api_token`, `product_reservation_yield`, `product_learn_history`, `require_file_colors`,
`filament_aliases`, `printer_hours_set`), które
oficjalna wersja po prostu pomija, i własne tabele zakładane przez `create_all` bez migracji:
`custom_queue_item_tags` (tagi ustawione zadaniu w oknie druku), `custom_queue_reservations`
(rezerwacje z planu osi czasu i planera produktów), `custom_slot_reload_prompts` (sloty pytające „Ta sama szpula?”),
`custom_plate_clears` (momenty zdjęcia płyty, do nauki prognozy), `custom_decision_traces`
(ślad decyzji kolejki, 30 dni) oraz tabele produktów
`custom_products`, `custom_product_parts`, `custom_product_plates`, `custom_product_plate_parts`,
`custom_product_orders`, `custom_product_jobs`, `custom_product_stock`, `custom_product_skus` i
`custom_base_orders` (kolumny dodane później, np. `custom_base_orders.ship_by` i
`custom_queue_reservations.source`, mają swoje `ALTER TABLE` na końcu migracji w
`core/database.py`; `source` ma wartości „plan”, „user” i „released”, ta ostatnia to zwolniona
rezerwacja planera, która niczego nie rezerwuje, i nie potrzebuje zmiany schematu). Oficjalny
obraz ich nie zna i nie czyta, więc powrót działa jak dotąd (zarezerwowane zadania wracają do
„Dowolna”, zadania planera zostają zwykłymi zadaniami kolejki); wiersz zadania usuniętego w tym czasie jest pomijany. Dwa ustawienia kontroli filamentu fork zapisuje
przy starcie, jeśli ich nie ma (każdy slot osobno, 5 %); bez nich kontrola działa jak w
upstream. Szpule slotów to zwykłe szpule magazynu i po powrocie zostają w nim (aktywne i
zarchiwizowane). Pliki
wysłane z OrcaSlicer to zwykłe pliki biblioteki (z `source_type = "orcaslicer"`),
więc po powrocie na oficjalny obraz zostają w folderze „OrcaSlicer”.

## Jak działa aktualizacja

1. **Sync upstream release** (`.github/workflows/sync-upstream.yml`) codziennie
   o 04:23 UTC sprawdza ostatnie wydanie upstream. Jeśli `custom` nie jest
   jeszcze na nim zbudowany, robi `git rebase <tag>` i force-pushuje `custom`.
2. Push na `custom` uruchamia **Custom image** (`.github/workflows/custom-image.yml`):
   testy poprawek (lint, typecheck frontendu, testy backendu i frontendu dla zmienionych
   miejsc) i sprawdzenie typów backendu (basedpyright w środowisku z
   `requirements-typecheck.lock`: błędy z baseline'u upstream przechodzą, każdy inny,
   czyli każdy w kodzie poprawek, zatrzymuje build; baseline'u fork nie zmienia), a
   potem build arm64 na natywnym runnerze ARM i push do GHCR.
3. W Coolify: **Redeploy** zasobu bambuddy (pobiera nowy `:custom`).

Gdy rebase trafi na konflikt, workflow zostawia `custom` bez zmian, zakłada
issue z listą plików i kończy się błędem (GitHub wysyła maila). Wtedy rebase
robi się ręcznie, patrz niżej.

Oba workflowy można też odpalić ręcznie: *Actions → workflow → Run workflow*
(sync przyjmuje opcjonalnie konkretny tag).

### Sekret SYNC_TOKEN (wymagany do automatycznego pusha)

Wbudowany `GITHUB_TOKEN` nie może pushować zmian w `.github/workflows/`, a
prawie każde wydanie upstream je zmienia. Dlatego sync potrzebuje tokenu:

1. GitHub → *Settings → Developer settings → Fine-grained tokens → Generate new token*.
2. *Repository access*: **Only select repositories** → `mteden-dev/bambuddy`.
3. *Permissions → Repository*: **Contents: Read and write**, **Workflows: Read and write**.
4. Skopiuj token i dodaj w forku: *Settings → Secrets and variables → Actions →
   New repository secret*, nazwa `SYNC_TOKEN`.

Bez tokenu sync nadal wykrywa nowe wydania, ale zamiast pusha zakłada issue.

## Ręczny rebase (konflikt)

```bash
git fetch upstream --tags
git checkout custom
git rebase vX.Y.Z          # tag nowego wydania
# rozwiąż konflikty, potem: git add … && git rebase --continue
git push --force-with-lease origin custom
```

Remote'y lokalnie: `origin` = fork (mteden-dev), `upstream` = maziggy.

Commity przeniesione z PR-ów upstream (np. #3643) wyrzuca się z `custom`, gdy
ich PR wejdzie do wydania, na którym robimy rebase: przy konflikcie w tych
plikach `git rebase --skip` dla tego commita, a jeśli rebase przeszedł bez
konfliktu, sprawdź `git log`, czy commit nie został zdublowany.

## Coolify

Przed pierwszym przełączeniem:

1. Sprawdź wersję obecnej instalacji (stopka / *Settings → About* w bambuddy).
   Musi być **taka sama albo starsza** niż wersja obrazu `custom` (np. `1.3.1`).
   Jeśli działa tam nowsza wersja albo beta/daily, poczekaj, aż `custom`
   dojdzie do tej wersji: cofnięcie bazy o wersję w dół nie jest wspierane.
2. Zrób kopię danych: w bambuddy *Settings → Backup* (kopia lokalna) albo
   kopia wolumenu `/app/data` z poziomu Coolify / Dockera.

Potem w zasobie Docker Compose zmień tylko obraz, wolumeny zostają te same:

```yaml
services:
  bambuddy:
    image: ghcr.io/mteden-dev/bambuddy:custom
```

Powrót na oficjalną wersję: przywróć `image: ghcr.io/maziggy/bambuddy:latest`
(lub konkretną wersję, nie starszą niż ta, na której był build `custom`) i Redeploy.
