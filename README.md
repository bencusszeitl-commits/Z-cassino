# Z Casino

A Node.js szerver szolgálja ki a weboldalt és továbbítja az API- és WebSocket-kéréseket a Python játékszervernek. Indításkor a Node.js automatikusan elindítja a Python szervert is. Az interneten megosztható címhez ezen a gépen továbbra is ngrok-alagút szükséges (vagy más nyilvános tárhely/porttovábbítás).

A HTML, CSS és a `JS` mappában lévő böngészős JavaScript a játékos böngészőjében fut; ez szükséges a felülethez. A Node.js kiszolgálja ezeket a fájlokat, de nem alakítja őket szerveroldali kóddá. A játékszabályok, a bejelentkezés és a zsetonegyenleg ellenőrzése a `server.py` Python backendben marad.

## Node.js és indítás Windows alatt

Ehhez a projekthez a Node.js futtatható fájlja a `node-v26.14.0-win-x64` mappában található, ezért nem kell külön Node.js-t telepíteni, és a projekthez nem kell `npm install`. A Python 3-nak telepítve kell lennie, és a `python` parancsnak működnie kell.

### 1. Node.js szerver és Python backend indítása

Nyiss egy PowerShell-ablakot, majd futtasd:

```powershell
cd "C:\Users\local_user\Desktop\programozás\cassino"
.\node-v26.14.0-win-x64\node.exe .\server.js
```

A Node.js a `server.js` alapján elindítja a Python backendet a `127.0.0.1:8001` címen, és megvárja, amíg az készen áll. Ezután a weboldal helyben a <http://localhost:8000> címen érhető el. A `8001`-es backendport csak helyi használatra van beállítva; a játékosok a Node.js szerver `8000`-es portját használják.

Hagyd nyitva ezt a PowerShell-ablakot, amíg fut a játék. Ha a `python` parancs nem található, állítsd be a Python telepítési útvonalát ugyanebben az ablakban, mielőtt elindítod a Node.js-t:

```powershell
$env:PYTHON = "C:\Python\python.exe"
```

A fenti példában a `C:\Python\python.exe` helyére a gépeden lévő `python.exe` tényleges elérési útját írd.

### 2. Nyilvános link készítése ngrokkal

Ha másoknak, az interneten keresztül szeretnéd elküldeni az oldalt, nyiss egy második PowerShell-ablakot, majd futtasd:

```powershell
ngrok http 8000
```

Igen, a saját gépeden futó szerver nyilvános, ideiglenes linkjéhez továbbra is kell ngrok (vagy más alagút szolgáltatás). Helyi használathoz nem kell; külön tárhely vagy megfelelő routeres porttovábbítás esetén szintén kiváltható.

Ha az ngrok kéri, állítsd be a saját fiókod hitelesítő tokenjét. Ne oszd meg a tokent, és ne mentsd a projekt fájljaiba. Az ngrok által megjelenített HTTPS-címet oszd meg a játékosokkal. Mindkét ablakot hagyd nyitva, amíg használjátok a szervert. Az ingyenes ngrok-cím újraindításkor megváltozhat.

## Biztonság és adatkezelés

Az API, a játéklogika és a zsetonegyenleg a Python szerveren fut. A böngészőből érkező adatokat a szervernek kell ellenőriznie, nem szabad megbízhatónak tekinteni. A Node.js publikus belépési pontként működik, a Python backend pedig nem érhető el közvetlenül a hálózatról.

A HTML, CSS és frontend JavaScript a játékos böngészőjébe kerül, ezért a játékosok meg tudják nézni és módosítani tudják a frontend kódját a saját böngészőjükben. A csalás ellen az véd, ha a szerver maga ellenőrzi a játékosok műveleteit és az egyenlegváltozásokat. A `server.js` Node.js kapu/proxy; nem helyettesíti a `server.py` backend játékszerverét.

A rulett, a Blackjack és a póker logikája egyaránt a `server.py` fájlban van; nincs külön Python-fájl játékonként. A böngészős játék-JavaScript a felületet jeleníti meg, és a szervernek küld műveletkéréseket. A pókerbot is a szerveren lép, a böngésző pedig nem módosíthatja közvetlenül a mentett zsetonegyenleget.

A póker- és Blackjack-asztalok játékosonként legfeljebb hat helyet kezelnek. A szerver automatikusan szabad asztalhoz osztja a belépőket, és új asztalt nyit, ha minden meglévő megtelt. Az osztás új lapjai animálva jelennek meg.

Az SQLite-adatbázis alapértelmezésben a projekt gyökerében lévő `casino.sqlite3` fájlban tárolódik. A fájl törlése a felhasználók és zsetonegyenlegek elvesztésével jár. A zsetonok virtuális kreditek; ne használj valódi pénzt vagy pénzre váltható kreditet.

## Admin felület

Bejelentkezés után az engedélyezett adminfiók az **ADMIN** hivatkozással vagy a `/admin` címen nyithatja meg a felületet. A szerveroldali felhasználónév-lista védi az oldalt, az admin JavaScriptet és az admin API-kat is. A felület 10 másodpercenként, teljes oldalfrissítés nélkül frissíti a játékoslistát és játékonként az aktív asztalok számát. A játékos részleteinél zsetont lehet jóváírni vagy levonni, új jelszót beállítani, illetve a fiókot kitiltani vagy a kitiltást feloldani. A kitiltás visszavonja a meglévő munkameneteket, és blokkolja az új belépést és játékműveleteket; adminfiók nem tiltható ki. A beérkezett zsetonsegítség- és jelszó-visszaállítási kérések jelölést kapnak.

A játékos a **Profil** menüben módosíthatja a jelszavát és opcionálisan napi költési keretet állíthat be. A szerver a napi keretet a rulett-, Blackjack- és póker-tét/belépő levonásakor ellenőrzi. Nulla zsetonnál segítségkérés küldhető az adminnak; az elfelejtett jelszó űrlap szintén admin értesítést hoz létre, jelszót azonban csak az admin állíthat be.

Az adminlista tartósan a projekt szerverkonfigurációjában van beállítva: `sanyika`, `habarcs`, `habarcs02` és `buda` (a kis- és nagybetű nem számít). Módosításához a `server.py` fájlban az `ADMIN_USERNAMES` értékét kell frissíteni.

A jelszavak megtekintése szándékosan nem lehetséges: a szerver csak jelszó-ellenőrző hash-t tárol. A hash nem visszafejthető jelszó, és nem kerül az admin API válaszába.

## Leállítás

A Node.js-t futtató PowerShell-ablakban nyomj `Ctrl+C`-t; ez leállítja a Node.js szervert és az általa indított Python backendet is. Az ngrok leállításához nyomj `Ctrl+C`-t a másik ablakban.
