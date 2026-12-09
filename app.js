const cards = Array.from(document.querySelectorAll('.game-card'));
const categoryControls = Array.from(document.querySelectorAll('[data-filter]'));
const searchInput = document.getElementById('game-search');
const emptyState = document.getElementById('empty-state');
const gamesHeading = document.getElementById('games-heading');
const gameDialog = document.getElementById('game-dialog');
const dialogTitle = document.getElementById('dialog-title');
const dialogDescription = document.getElementById('dialog-description');
const dialogArt = document.getElementById('dialog-art');
const gamePlayArea = document.getElementById('game-play-area');
const dialogNote = document.getElementById('dialog-note');
const toast = document.getElementById('toast');
const balance = document.getElementById('balance');
const bonusButton = document.getElementById('bonus-button');
const soundToggle = document.getElementById('sound-toggle');
const profileNav = document.getElementById('profile-nav');

let activeFilter = 'all';
let virtualBalance = 0;
let bonusClaimed = false;
let toastTimeout;
let activeGameCleanup;
let activeUser;

const wallet = {
    getBalance() {
        return virtualBalance;
    },
    setServerBalance(nextBalance) {
        if (!Number.isSafeInteger(nextBalance) || nextBalance < 0) {
            throw new RangeError('A szerver érvénytelen zsetonegyenleget küldött.');
        }
        virtualBalance = nextBalance;
        balance.textContent = activeUser ? virtualBalance.toLocaleString('hu-HU') : '—';
    },
    playAction() {
        if (window.CasinoSfx) window.CasinoSfx.jump();
    },
    playResult(result) {
        if (result === 'win') {
            if (window.CasinoSfx) window.CasinoSfx.coin();
            if (window.CasinoVfx) {
                const bounds = gamePlayArea.getBoundingClientRect();
                window.CasinoVfx.burst(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2, '#d7b76a', 30);
            }
        } else if (result === 'loss' && window.CasinoSfx) {
            window.CasinoSfx.hit();
        }
    }
};

const headings = {
    all: 'Népszerű játékok',
    live: 'Rulett és kártya',
    table: 'Asztali játékok',
    poker: 'Póker',
    favorites: 'Kedvenc játékaim'
};

function normalizeText(value) {
    return value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase('hu');
}

function showToast(message) {
    window.clearTimeout(toastTimeout);
    toast.textContent = message;
    toast.classList.add('is-visible');
    toastTimeout = window.setTimeout(() => toast.classList.remove('is-visible'), 2800);
}

// Biztonságos bejelentkezési ablak megnyitás: ha az auth.js nem töltött be, nem omlik össze csendben.
function openAuth() {
    if (window.CasinoAuth && typeof window.CasinoAuth.open === 'function') {
        window.CasinoAuth.open();
        return true;
    }
    console.error('A window.CasinoAuth nem elérhető. Ellenőrizd a JS/auth.js fájlt és a Console hibáit.');
    showToast('A bejelentkezés nem töltődött be. Nézd meg az F12 → Console részt.');
    return false;
}

function renderGames() {
    const query = normalizeText(searchInput.value.trim());
    let visibleCount = 0;

    cards.forEach((card) => {
        const matchesFilter = activeFilter === 'all'
            || (activeFilter === 'favorites'
                ? card.querySelector('.favorite-button').getAttribute('aria-pressed') === 'true'
                : card.dataset.category.split(' ').includes(activeFilter));
        const matchesQuery = normalizeText(`${card.dataset.name} ${card.dataset.category}`).includes(query);
        const isVisible = matchesFilter && matchesQuery;

        card.hidden = !isVisible;
        if (isVisible) visibleCount += 1;
    });

    gamesHeading.textContent = headings[activeFilter];
    emptyState.hidden = visibleCount > 0;
}

function setFilter(filter) {
    activeFilter = filter;
    profileNav.classList.remove('is-active');

    categoryControls.forEach((control) => {
        const isActive = control.dataset.filter === filter;
        control.classList.toggle('is-active', isActive);
        if (control.matches('.nav-link')) {
            if (isActive) control.setAttribute('aria-current', 'page');
            else control.removeAttribute('aria-current');
        }
    });

    renderGames();
}

function cleanupActiveGame() {
    if (typeof activeGameCleanup === 'function') {
        try {
            activeGameCleanup();
        } catch (error) {
            console.error('A játék takarítása közben hiba történt.', error);
        }
        activeGameCleanup = undefined;
    }
    gamePlayArea.replaceChildren();
    gamePlayArea.hidden = true;
    dialogDescription.hidden = false;
}

function closeGameDialog() {
    cleanupActiveGame();
    if (gameDialog.open) gameDialog.close();
}

function openGame(card) {
    if (!activeUser) {
        openAuth();
        showToast('A játék indításához először jelentkezz be.');
        return;
    }
    cleanupActiveGame();
    dialogTitle.textContent = card.dataset.name;
    dialogDescription.textContent = card.dataset.description;
    dialogArt.textContent = card.dataset.symbol;
    const mountGame = window.CasinoGames && window.CasinoGames[card.dataset.game];

    if (typeof mountGame === 'function') {
        dialogDescription.hidden = true;
        gamePlayArea.hidden = false;
        dialogNote.hidden = false;
        try {
            activeGameCleanup = mountGame(gamePlayArea, wallet);
        } catch (error) {
            // Ha a játék kódja hibát dob, az ablak akkor is megnyílik, és látszik, mi a baj.
            console.error('A(z) ' + card.dataset.game + ' játék indítása nem sikerült.', error);
            const failure = document.createElement('p');
            failure.className = 'game-unavailable';
            failure.textContent = 'A játék indítása nem sikerült: ' + error.message;
            gamePlayArea.replaceChildren(failure);
            showToast('Hiba a játék indításakor. Nézd meg az F12 → Console részt.');
        }
    } else {
        dialogDescription.hidden = false;
        gamePlayArea.hidden = false;
        dialogNote.hidden = false;
        const notice = document.createElement('p');
        notice.className = 'game-unavailable';
        notice.textContent = 'Ez a játék még nincs bekötve.';
        gamePlayArea.replaceChildren(notice);
        console.warn('Nincs regisztrált játék ezzel a névvel: ' + card.dataset.game
            + '. Ellenőrizd, hogy a JS fájl neve egyezik-e a HTML-ben lévő script címével.');
    }

    if (!gameDialog.open) gameDialog.showModal();
}

function requireLoginOverlay() {
    const overlay = document.createElement('div');
    overlay.className = 'login-required-overlay';
    overlay.innerHTML = `
        <div class="login-required-card">
            <div class="login-required-icon">🔒</div>
            <h3>Bejelentkezés szükséges</h3>
            <p>A játékok kipróbálásához és a zsetonegyenleg megtekintéséhez először jelentkezz be vagy regisztrálj.</p>
            <button class="button button-gold" type="button" id="login-required-btn">Bejelentkezés / Regisztráció</button>
        </div>
    `;
    const btn = overlay.querySelector('#login-required-btn');
    btn.addEventListener('click', () => {
        if (openAuth()) showToast('Jelentkezz be a folytatáshoz.');
    });
    return overlay;
}

function applyLoginState() {
    const signedIn = Boolean(activeUser);
    balance.textContent = signedIn ? virtualBalance.toLocaleString('hu-HU') : '—';

    cards.forEach((card) => {
        const openBtn = card.querySelector('.game-open');
        const existing = card.querySelector('.login-required-overlay');
        if (!signedIn) {
            card.classList.add('login-required');
            if (openBtn) {
                openBtn.disabled = true;
                openBtn.setAttribute('aria-disabled', 'true');
                openBtn.setAttribute('aria-label', `${card.dataset.name} - Bejelentkezés szükséges`);
            }
            if (!existing) card.appendChild(requireLoginOverlay());
        } else {
            card.classList.remove('login-required');
            if (openBtn) {
                openBtn.disabled = false;
                openBtn.removeAttribute('aria-disabled');
                openBtn.setAttribute('aria-label', `${card.dataset.name} indítása`);
            }
            if (existing) existing.remove();
        }
    });

    // A napi ajándék csak bejelentkezve és csak akkor elérhető, ha még nincs átvéve.
    bonusButton.disabled = !signedIn || bonusClaimed;
}

if (window.CasinoSfx) {
    soundToggle.addEventListener('click', () => {
        const enabled = window.CasinoSfx.setEnabled(!window.CasinoSfx.isEnabled());
        soundToggle.textContent = enabled ? 'SFX BE' : 'SFX KI';
        soundToggle.setAttribute('aria-pressed', String(enabled));
        soundToggle.setAttribute('aria-label', `Hanghatások ${enabled ? 'kikapcsolása' : 'bekapcsolása'}`);
    });
} else {
    soundToggle.disabled = true;
    soundToggle.textContent = 'SFX N/A';
    soundToggle.setAttribute('aria-label', 'A hanghatások nem érhetők el');
}

categoryControls.forEach((control) => {
    control.addEventListener('click', () => setFilter(control.dataset.filter));
});

searchInput.addEventListener('input', renderGames);

document.querySelectorAll('.favorite-button').forEach((button) => {
    button.addEventListener('click', () => {
        const isFavorite = button.getAttribute('aria-pressed') !== 'true';
        const name = button.closest('.game-card').dataset.name;
        button.setAttribute('aria-pressed', String(isFavorite));
        button.textContent = isFavorite ? '−' : '+';
        button.setAttribute('aria-label', `${name} ${isFavorite ? 'eltávolítása a' : 'hozzáadása a'} kedvencekhez`);
        renderGames();
        showToast(isFavorite ? 'Játék hozzáadva a kedvenceidhez.' : 'Játék eltávolítva a kedvenceid közül.');
    });
});

document.querySelectorAll('.game-open').forEach((button) => {
    const card = button.closest('.game-card');
    const isPlayable = window.CasinoGames && typeof window.CasinoGames[card.dataset.game] === 'function';
    button.setAttribute('aria-label', `${card.dataset.name} ${isPlayable ? 'indítása' : 'részletei'}`);
    button.addEventListener('click', () => openGame(card));
});

document.querySelectorAll('[data-open-game]').forEach((button) => {
    button.addEventListener('click', () => {
        const selectedCard = cards.find((card) => card.dataset.game === button.dataset.openGame);
        if (selectedCard) openGame(selectedCard);
    });
});

profileNav.addEventListener('click', () => {
    profileNav.classList.add('is-active');
    if (window.CasinoAuth && typeof window.CasinoAuth.openProfile === 'function') {
        window.CasinoAuth.openProfile();
    } else {
        openAuth();
    }
});

document.getElementById('dialog-close').addEventListener('click', closeGameDialog);
document.getElementById('dialog-done').addEventListener('click', closeGameDialog);
gameDialog.addEventListener('close', cleanupActiveGame);
document.addEventListener('casino:logout-requested', () => {
    if (gameDialog.open) closeGameDialog();
});
document.addEventListener('casino:auth-changed', (event) => {
    activeUser = event.detail.user;
    if (activeUser) {
        wallet.setServerBalance(activeUser.credits);
        bonusClaimed = Boolean(activeUser.bonusClaimedToday);
        document.getElementById('bonus-title').textContent = bonusClaimed ? 'Ajándék átvéve' : 'Napi ajándék';
        document.getElementById('bonus-caption').textContent = bonusClaimed
            ? 'Holnap újra várunk!'
            : '+500 virtuális zseton';
    } else {
        wallet.setServerBalance(0);
        balance.textContent = '—';
        bonusClaimed = false;
        document.getElementById('bonus-title').textContent = 'Napi ajándék';
        document.getElementById('bonus-caption').textContent = '+500 virtuális zseton';
    }
    applyLoginState();
});

gameDialog.addEventListener('click', (event) => {
    if (event.target === gameDialog) closeGameDialog();
});

bonusButton.addEventListener('click', () => {
    if (!activeUser) {
        openAuth();
        showToast('A napi ajándék átvételéhez jelentkezz be.');
        return;
    }
    if (bonusClaimed) return;

    bonusButton.disabled = true;
    fetch('/api/bonus', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: '{}'
    }).then(async (response) => {
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'A napi ajándék átvétele nem sikerült.');
        wallet.setServerBalance(result.credits);
        bonusClaimed = true;
        document.getElementById('bonus-title').textContent = 'Ajándék átvéve';
        document.getElementById('bonus-caption').textContent = 'Holnap újra várunk!';
        if (window.CasinoSfx) window.CasinoSfx.coin();
        showToast('Jóváírtunk 500 virtuális zsetont. Jó játékot!');
    }).catch((error) => {
        bonusButton.disabled = false;
        showToast(error.message);
    });
});

// Kezdőállapot
renderGames();
applyLoginState();

// Az auth.js előbb futhat, mint ez a fájl, így az esemény elveszhetett: újra lekérdezzük a bejelentkezési állapotot.
if (window.CasinoAuth && typeof window.CasinoAuth.refresh === 'function') {
    Promise.resolve(window.CasinoAuth.refresh()).catch((error) => {
        console.error('A bejelentkezési állapot lekérdezése nem sikerült.', error);
    });
}