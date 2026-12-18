# Učení neuronové sítě za běhu (posilované učení)

Všechny živé simulace řídí jedna společná neuronová síť (MLP 44 → 48 → 32 → 1). Síť ohodnotí každou možnou akci: převzetí úkolu, jízdu k nabíječce, návrat domů, čekání nebo krok do sousední buňky. Volba robota je přímo výstup sítě. Do skóre nevstupují žádné ručně psané bonusy, penalizace ani pravidla. Váhy se mění z každého běhu, takže se chování mění jen učením.

## Co je pevně dané a co se učí

| Pevně dané (bezpečnost a pravidla světa) | Učí se síť |
|---|---|
| zdi, regály, překážky a energie na krok vyřadí nemožné akce | který úkol vzít a kterým robotem |
| centrální validátor nikdy neprovede kolizi ani prohození pozic | kdy a kam jet nabíjet, kdy parkovat nebo čekat |
| s kriticky nízkou baterií na cestě k nabíječce robot jen čeká nebo jede blíž | každý krok: kudy jet, kdy uhnout, kdy počkat |
| nemožné přiřazení (nosnost, energie) se síti nenabídne | jak se vyhnout přeplněným místům a kolizním návrhům |

Kroky celé flotily se vybírají společně. Hledá se kombinace bez kolizí s nejvyšším součtem skóre sítě (Hungarian přiřazení s větvením přes zakázaná prohození). Jeden robot tak může uhnout, když to celé flotile přinese víc než čekání obou. O uhnutí rozhodují skóre sítě, ne pevné pravidlo.

## Algoritmus

Policy je softmax skóre sítě přes možnosti jednoho rozhodnutí (teplota 3). Učení používá REINFORCE s klouzavým baseline (`apps/backend/app/neural/online.py`):

- **pohyb**: odměna za krok = zkrácení vzdálenosti k cíli − 0,2 za každý tick, +1,5 za dojetí do cíle a −1 při kolizním návrhu. Výnos je diskontovaný součet přes 12 ticků (γ = 0,9). Kratší trasa a méně kroků tedy dávají vyšší výnos;
- **kolizní návrh**: akce, kterou síť chtěla a která se kvůli kolizi neprovedla, dostane přímo zápornou výhodu −1;
- **dispečink**: optimistická doba úkolu, nabíjení nebo parkování dělená skutečnou dobou. Nedokončené přiřazení při selhání běhu dostane −1;
- **průzkum**: v 5 % rozhodnutí síť zkusí náhodnou povolenou možnost, aby objevila kratší trasy. Generátor je seedovaný, takže běh je pro dané váhy reprodukovatelný. Headless experimenty se spouštějí bez průzkumu;
- **vážení průzkumu**: flotila nelosuje podle softmaxu, ale bere možnost s nejvyšším skóre a v 5 % případů náhodnou. Rozhodnutí, které dopadlo hůř než obvykle, se proto váží oříznutým poměrem min(1, p / b): p je pravděpodobnost zvolené možnosti podle sítě a b pravděpodobnost, že ji flotila skutečně zvolila. Rozhodnutí, které dopadlo lépe, si nechá plnou váhu (viz Ztuhnutí sítě);
- **aktualizace**: každých 64 ticků a na konci běhu jeden krok gradientu (ořez normy gradientu na 1, slabé přitažení k předtrénovaným vahám). Nové váhy se uloží do PostgreSQL a od dalšího ticku je používají všechny běžící i nové simulace. Po restartu se obnoví.

## Stabilita učení

Bez dalších pojistek se síť na velkém skladu nejdřív zlepšovala a po zhruba 2 500 aktualizacích se začala zhoršovat, až skončila v opakovaném zaseknutí flotily (viz níže). Učení proto má tři pojistky:

- **zmenšování kroku**: učební krok na mapě je 0,01 / √(1 + aktualizace na mapě / 500), nejméně 0,002. Váhy se tak postupně ustálí a nepřestávají se pořád posouvat. Každá nová mapa začíná s plným krokem;
- **omezení změny politiky (trust region)**: jedna aktualizace smí změnit rozhodování sítě nejvýš o průměrnou KL divergenci 0,0005 na rozhodnutí. Větší krok se půlí, dokud se do limitu nevejde. Běžný krok má 0,0001–0,0004 a limit se uplatní hlavně při zaseknutí, kdy gradient vyskočí;
- **návrat k ověřeným vahám**: váhy se na mapě stanou ověřenými, až s nimi síť dokončí tři běhy za sebou. Pro každou mapu se drží nejvýš tři ověřené sady, napřed ta s nejdelší řadou dokončení. Po třech neúspěšných bězích za sebou se síť vrátí k nejlepším ověřeným vahám a učí se dál od nich;
- **zahození nespolehlivých vah**: když obnovené váhy znovu třikrát za sebou selžou, než dokončí jediný běh, nebo už byly obnovené třikrát, zahodí se a přijde na řadu další ověřená sada;
- **nový začátek**: když na mapě nezbydou žádné ověřené váhy a zároveň se právě zahodily, nebo z posledních 15 běhů dříve dokončené mapy doběhla méně než třetina, začne učení znovu od předtrénovaných vah.

Váhy jsou sdílené, takže návrat i nový začátek platí pro všechny mapy. První verze pojistek si pamatovala váhy po jediném nejrychlejším běhu. V živé simulaci na skladu 45 × 64 to byly váhy ze zkolabované linie, které dokončily jen náhodou. Síť se k nim 18krát vrátila a běh hned po návratu selhal v 16 ze 17 případů. Učení se tak točilo v kruhu: návrat, tři selhání, návrat. Proto se dnes za ověřené berou jen váhy s řadou dokončení a selhávající váhy se zahazují.

Pojistky nemění rozhodování sítě, jen to, jak velké změny vah se z jednoho běhu naučí. Matematiku gradientu ověřuje porovnání s numerickou derivací (relativní chyba 10⁻⁷).

### Dlouhé učení na velkém skladu

Generovaný sklad 64 × 64 s 32 roboty a 200 úkoly ([scénář](generated-64x64-scenario.json)). Předtrénovaná síť se na něm v prvním běhu zasekne kolem 86–92 doručených úkolů. V živé aplikaci bez pojistek se síť během opakovaného tréninku nejdřív naučila sklad dokončovat a zrychlila z asi 1 750 na 1 450–1 550 kroků. Po zhruba 2 500 aktualizacích se začala zhoršovat. Kolem 4 100. aktualizace skončila v opakovaném zaseknutí (asi 70 doručených úkolů, 10–30 tisíc kolizních návrhů na běh) a ze 130 dalších běhů dokončila jen 3. Tehdy se váhy učily i z jiných map současně.

`scripts/online-learning-curve.py --scenario` opakuje trénink na tomto skladu od předtrénovaných vah se všemi pojistkami, 160 běhů a 3 902 aktualizací ([data](stability-64x64.json)). Průměry dokončených běhů po dvaceti:

| Běhy | Dokončeno | Kroky | Ujeté buňky | Kolizní návrhy | Učební krok na konci |
|---|---:|---:|---:|---:|---:|
| 1–20 | 14/20 | 1 693 | 36 437 | 1 949 | 0,0071 |
| 21–40 | 18/20 | 1 527 | 32 819 | 1 773 | 0,0059 |
| 41–60 | 20/20 | 1 501 | 32 852 | 1 785 | 0,0051 |
| 61–80 | 19/20 | 1 528 | 33 603 | 1 808 | 0,0046 |
| 81–100 | 20/20 | 1 541 | 33 981 | 1 825 | 0,0041 |
| 101–120 | 20/20 | 1 552 | 34 334 | 1 912 | 0,0038 |
| 121–140 | 18/20 | 1 531 | 33 978 | 1 844 | 0,0036 |
| 141–160 | 18/20 | 1 527 | 33 786 | 1 840 | 0,0034 |

Prvních šest běhů se zaseklo. Od sedmého síť sklad dokončuje (147 ze 154 běhů). Posledních 40 běhů je proti prvním pěti dokončeným o 15,5 % rychlejších (1 529 proti 1 809 krokům) s o 12,7 % kratšími trasami. Druhé opakování s jiným seedem průzkumu dopadlo obdobně: od 8. běhu dokončilo 144 ze 153 běhů, o 12,6 % méně kroků a o 9,8 % kratší trasy (data tohoto opakování nejsou v repozitáři). Ani jedno opakování se nezaseklo třikrát za sebou, takže návrat k vahám nebyl potřeba. Nebyl by potřeba ani podle dnešních pravidel (přehráno na naměřených výsledcích obou opakování).

Omezení: jde o dva běhy učení na jednom skladu do 3 900 aktualizací. Kontrolní běh bez pojistek na stejném skladu do 2 400 aktualizací také nezkolaboval. Měření tedy ukazuje, že pojistky učení nezhoršují a že s nimi zůstává stabilní, ale samo nedokazuje, který mechanismus kolapsu zabránil. V posledních 20 bězích druhého opakování mírně přibylo kolizních návrhů a čekání.

### Zotavení ze zkolabovaného modelu

Sklad 45 × 64 s 32 roboty a 200 úkoly ([scénář](generated-45x64-scenario.json)). Živý model po více než 9 900 aktualizacích (kolaps a cyklení návratů výše, [checkpoint](collapsed-checkpoint.json) bez historie běhů) pokračuje v opakovaném tréninku s novými pravidly. Pro srovnání stejný sklad od předtrénovaných vah. Po 100 bězích, průměry dokončených běhů po dvaceti:

| Běhy | Ze zkolabovaného modelu ([data](resume-45x64.json)) | Opakování s jiným seedem ([data](resume-45x64-offset1000.json)) | Od předtrénovaných vah ([data](fresh-45x64.json)) |
|---|---|---|---|
| 1–20 | 5/20, 1 508 kroků | 6/20, 1 430 kroků | 19/20, 1 266 kroků |
| 21–40 | 20/20, 1 252 | 18/20, 1 264 | 19/20, 1 185 |
| 41–60 | 20/20, 1 219 | 20/20, 1 216 | 20/20, 1 168 |
| 61–80 | 19/20, 1 189 | 20/20, 1 183 | 18/20, 1 173 |
| 81–100 | 18/20, 1 152 | 18/20, 1 168 | 17/20, 1 156 |

Zkolabovaný model neměl ověřené váhy a ze 14 běhů dokončil 4, v opakování 2. V 15. běhu bylo z posledních 15 běhů dokončeno méně než třetina, takže učení začalo znovu od předtrénovaných vah. Od té doby síť sklad spolehlivě dokončuje (158 ze 170 dalších běhů v obou opakováních) a zrychluje: posledních 20 běhů je o 24 % a 18 % rychlejších než dokončené běhy prvních dvaceti a ujeté buňky klesly z 32,5 a 30,8 tisíce na 24,8 tisíce. Návrat k ověřeným vahám nebyl potřeba ani jednou. Od předtrénovaných vah síť zrychlila o 9 % (1 266 → 1 156 kroků) a skončila na stejné úrovni.

### Ztuhnutí sítě

Ani s pojistkami se živá simulace na skladu 45 × 64 dlouhodobě nezlepšovala. Po novém začátku od předtrénovaných vah dokončila 50 z 50 běhů, ale od zhruba 150. běhu spolehlivost klesala až na 70–74 %. V 410. běhu se síť vrátila k ověřeným vahám, chvíli dokončovala 49 z 50 a potom se zhoršovala znovu. Selhání přicházela hlavně těsně před koncem: poslední robot s úkolem stál a čekal, i když měl volnou objížďku.

Příčina byla v učení z průzkumu. Když flotila zkusí náhodnou možnost, kterou síť považuje za téměř vyloučenou, a ta dopadne špatně, učení ji dál tlačí dolů, i když už má pravděpodobnost skoro nulovou. Náhodné možnosti dopadají většinou hůř, takže rozdíly skóre rostly bez omezení a síť „ztuhla“. Na vzorku rozhodnutí ve stejném běhu:

| Váhy | Medián rozdílu nejlepšího a druhého skóre / teplota | Medián pravděpodobnosti nejlepší možnosti | Tahy s jistotou nad 99,9 % |
|---|---:|---:|---:|
| Předtrénované | 2,3 | 0,86 | 0 % |
| Živé po 10 000 aktualizacích (předchozí kolaps) | 9 062 | 1,00 | 100 % |
| Živé po 20 000 aktualizacích | 206 | 1,00 | 91 % |

Ztuhlá síť nereaguje na odměny a omezení KL divergence ji nezastaví: pravděpodobnosti se už skoro nemění, takže divergence vychází téměř nulová. Robotovi u konce dávala síť za čekání skóre +159 a za objížďku −654.

Oprava váží rozhodnutí s horším výsledkem oříznutým poměrem min(1, p / b) (viz Algoritmus). Možnost, kterou síť skoro vylučuje, se tak dál netlačí dolů. První verze vážila i rozhodnutí s lepším výsledkem: síť neztuhla, ale přestala se zlepšovat (300 běhů kolem 1 250–1 280 kroků). Náhodná možnost, která dopadla lépe než volba sítě, je přitom objev, ze kterého se má síť učit naplno.

Pokus `scripts/online-learning-curve.py --scenario` na skladu 45 × 64, 300 běhů od předtrénovaných vah. Kontrola počítá gradient postaru, ostatní pojistky jsou stejné. Průměry dokončených běhů:

| Varianta | Dokončeno v bězích 51–300 | Kroky v bězích 51–100 → 251–300 | Kolizní návrhy v bězích 251–300 | Jistá rozhodnutí na začátku → na konci | Norma výstupní vrstvy na konci |
|---|---:|---:|---:|---:|---:|
| Kontrola ([data](saturation-control-45x64.json)) | 208/250 | 1 158 → 1 155 | 1 474 | 62 % → 74 % (93 % před návratem) | 7,7 (13,9 před návratem) |
| Kontrola, jiný seed ([data](saturation-control-45x64-offset1000.json)) | 210/250 | 1 168 → 1 190 | 1 562 | 63 % → 89 % | 10,6 |
| S opravou ([data](saturation-fixed-45x64.json)) | 248/250 | 1 226 → 1 198 | 1 393 | 41 % → 61 % | 4,35 |
| S opravou, jiný seed ([data](saturation-fixed-45x64-offset1000.json)) | 247/250 | 1 241 → 1 213 | 1 373 | 42 % → 61 % | 4,32 |

Podíl jistých rozhodnutí zahrnuje i dispečink, kde je síť jistá už od začátku (předtrénované váhy mají normu výstupní vrstvy 4,2). Bez opravy síť nejdřív zrychlí víc, ale ztuhne a dokončí jen 83–84 % běhů. Návraty k ověřeným vahám ji na chvíli vyrovnají. S opravou zůstane síť pružná, dokončí 99 % běhů, s menším počtem kolizních návrhů, a zrychluje pomalu, ale bez přerušení: o 2 % mezi bloky 51–100 a 251–300, proti prvním 50 bězích o 6 %. Nejrychlejších bloků kontroly (1 155 kroků) za 300 běhů nedosáhne.

Pokračování z živého ztuhlého modelu po 21 340 aktualizacích ([checkpoint](saturated-checkpoint.json), [data](saturation-fixed-resume-45x64.json)) s opravou dokončilo 189 z 200 běhů (94,5 %) kolem 1 190 kroků. Ztuhnutí se nezhoršovalo (asi 70 % jistých rozhodnutí) a ani se samo nevrátilo. Stará verze živé simulace na stejném modelu přitom dokončovala 70–80 %.

Výchozí váhy vznikly učením s učitelem (napodobování klasického plánovače, `scripts/train-neural-fleet.py`). Od nich se síť dál učí sama.

## Měření

`scripts/online-learning-curve.py` spouští stejnou smyčku jako opakovaný trénink v živé session (průzkum, aktualizace po 64 ticích a na konci běhu, limit vzorků, zastavení zaseknuté flotily a pojistky stability). Šest vygenerovaných skladů (20×16 až 28×20, 4–8 robotů, 24–40 úkolů, polovina s jednoproudým průjezdem v obou směrech) se střídá 30 kol, celkem 180 běhů a 1 383 aktualizací vah. Před učením a po něm se síť vyhodnotí bez průzkumu a bez učení. Vyhodnocuje se na stejných šesti skladech a na šesti dalších, které se k učení nikdy nepoužily.

| Bez průzkumu, průměr na sklad | Před učením | Po 30 kolech | Změna |
|---|---:|---:|---:|
| **Trénované sklady** – dokončeno | 6/6 | 6/6 | |
| kroky do dokončení | 474,0 | 438,8 | −7,4 % |
| ujeté buňky | 2 092 | 1 870 | −10,6 % |
| kolizní návrhy | 55,5 | 56,7 | +2,1 % |
| čekání (robot-ticky) | 5,8 | 12,7 | +117 % |
| **Neviděné sklady** – dokončeno | 6/6 | 6/6 | |
| kroky do dokončení | 482,8 | 456,0 | −5,6 % |
| ujeté buňky | 2 130 | 2 005 | −5,9 % |
| kolizní návrhy | 42,5 | 49,3 | +16 % |
| čekání (robot-ticky) | 5,3 | 11,8 | +122 % |

Průměr všech šesti skladů během učení (s průzkumem) po pětici kol:

| Kola | Dokončeno | Kroky | Ujeté buňky | Kolizní návrhy |
|---|---:|---:|---:|---:|
| 1–5 | 30/30 | 466 | 2 105 | 139 |
| 6–10 | 30/30 | 478 | 2 101 | 135 |
| 11–15 | 30/30 | 464 | 1 901 | 131 |
| 16–20 | 30/30 | 448 | 1 861 | 130 |
| 21–25 | 30/30 | 452 | 1 856 | 120 |
| 26–30 | 30/30 | 454 | 1 938 | 134 |

Vykonané kolize byly ve všech bězích nulové; zabraňuje jim validátor. Výsledky ukazují, že se síť z opakovaných běhů učí rychlejší a kratší jízdu a že se zlepšení částečně přenese i na neviděné sklady. Pozor ale na omezení:

- zlepšení je mírné a vzorek malý (12 skladů, jeden seed učení), bez testu statistické významnosti;
- na neviděných skladech se zrychlení přenese jen částečně a kolizních návrhů tam přibylo; na trénovaných skladech jich je zhruba stejně;
- naučené chování víc čeká, což je obvyklá cena za kratší trasy v provozu;
- křivka po zhruba 15 kolech přestane klesat a mírně kolísá, protože průzkum i aktualizace pokračují;
- parametry (teplota, učební krok, odměna za provoz, pojistky stability) byly vybrány podle krátkých pokusů na trénovacích skladech se seedem 930000 a na velkém skladu níže.

Kompletní data: [curve.json](curve.json).

## Reprodukce

```bash
uv run --directory apps/backend python ../../scripts/online-learning-curve.py \
  --runs 30 --layouts 6 --output ../../docs/experiments/neural-online-rl/curve.json
```

Dlouhé učení na jednom skladu a navázání na uložený checkpoint:

```bash
uv run --directory apps/backend python ../../scripts/online-learning-curve.py \
  --scenario ../../docs/experiments/neural-online-rl/generated-64x64-scenario.json \
  --runs 160 --output ../../docs/experiments/neural-online-rl/stability-64x64.json
uv run --directory apps/backend python ../../scripts/online-learning-curve.py \
  --scenario ../../docs/experiments/neural-online-rl/generated-45x64-scenario.json \
  --resume ../../docs/experiments/neural-online-rl/collapsed-checkpoint.json \
  --runs 100 --output ../../docs/experiments/neural-online-rl/resume-45x64.json
```

V aplikaci ukazuje stránka **Strojové učení** křivku učení každého skladu z historie doběhnutých běhů. Tlačítko **Začít učení znovu** vrátí předtrénované váhy a smaže historii.
