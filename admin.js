'use strict';

const playerList = document.getElementById('player-list');
const playerCount = document.getElementById('player-count');
const tableCounts = document.getElementById('table-counts');
const message = document.getElementById('message');
const profileEmpty = document.getElementById('profile-empty');
const profileDetails = document.getElementById('profile-details');
const profileAlert = document.getElementById('profile-alert');
const refreshButton = document.getElementById('refresh');
const creditForm = document.getElementById('credit-form');
const debitForm = document.getElementById('debit-form');
const passwordResetForm = document.getElementById('password-reset-form');
const resolveCreditRequest = document.getElementById('resolve-credit-request');
const banPlayerButton = document.getElementById('ban-player');
let selectedPlayerId = null;
let selectedPlayerIsAdmin = false;

function setMessage(text, state) {
    message.textContent = text;
    message.dataset.state = state || 'normal';
}

async function requestJson(path, options) {
    const response = await fetch(path, {
        credentials: 'same-origin',
        cache: 'no-store',
        ...options
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'A kérés nem sikerült.');
    return result;
}

function addDetail(label, value) {
    const term = document.createElement('dt');
    term.textContent = label;
    const description = document.createElement('dd');
    description.textContent = value;
    profileDetails.append(term, description);
}

function renderProfile(player) {
    profileDetails.replaceChildren();
    addDetail('Felhasználónév', player.username);
    addDetail('Azonosító', String(player.id));
    addDetail('Zseton', Number(player.credits).toLocaleString('hu-HU'));
    addDetail('Regisztráció', new Date(player.createdAt * 1000).toLocaleString('hu-HU'));
    addDetail('Állapot', player.online ? 'Online' : 'Offline');
    addDetail('Aktív játékok', player.games.length ? player.games.join(', ') : 'Nincs');
    addDetail('Napi bónusz', player.bonusClaimedToday ? 'Már átvette' : 'Még nem vette át');
    addDetail('Napi költés', `${Number(player.spentToday || 0).toLocaleString('hu-HU')} / ${player.dailySpendLimit === null ? 'korlátlan' : Number(player.dailySpendLimit).toLocaleString('hu-HU')} zseton`);
    addDetail('Fiók állapota', player.isBanned ? 'Kitiltva' : 'Aktív');
    profileDetails.hidden = false;
    profileEmpty.hidden = true;
    creditForm.hidden = false;
    debitForm.hidden = false;
    passwordResetForm.hidden = false;
    resolveCreditRequest.hidden = !player.creditRequested;
    selectedPlayerIsAdmin = Boolean(player.isAdmin);
    banPlayerButton.hidden = selectedPlayerIsAdmin;
    banPlayerButton.disabled = false;
    banPlayerButton.dataset.banned = String(Boolean(player.isBanned));
    banPlayerButton.textContent = player.isBanned ? 'Kitiltás feloldása' : 'Játékos kitiltása';
    banPlayerButton.classList.toggle('admin-danger', !player.isBanned);

    const alerts = [];
    if (player.creditRequested) alerts.push('A játékos kért zsetonsegítséget.');
    if (player.resetRequested) alerts.push('A játékos elfelejtett jelszó miatt segítséget kért.');
    profileAlert.textContent = alerts.join(' ');
    profileAlert.hidden = alerts.length === 0;
    playerList.querySelectorAll('.admin-player').forEach((button) => {
        button.setAttribute('aria-pressed', String(Number(button.dataset.playerId) === player.id));
    });
}

async function showProfile(id) {
    selectedPlayerId = id;
    try {
        const { player } = await requestJson(`/api/admin/players/${encodeURIComponent(id)}`);
        renderProfile(player);
    } catch (error) {
        setMessage(error.message, 'error');
    }
}

function renderPlayers(players) {
    playerList.replaceChildren();
    if (!players.length) {
        const empty = document.createElement('p');
        empty.className = 'admin-empty';
        empty.textContent = 'Még nincs regisztrált játékos.';
        playerList.append(empty);
        return;
    }

    players.forEach((player) => {
        const button = document.createElement('button');
        button.className = 'admin-player';
        button.type = 'button';
        button.dataset.playerId = String(player.id);
        button.setAttribute('aria-pressed', String(player.id === selectedPlayerId));

        const identity = document.createElement('span');
        identity.className = 'admin-player-name';
        const status = document.createElement('span');
        status.className = `admin-status${player.online ? ' is-online' : ''}`;
        status.setAttribute('aria-label', player.online ? 'Online' : 'Offline');
        const name = document.createElement('span');
        name.textContent = player.username;
        identity.append(status, name);

        const meta = document.createElement('span');
        meta.className = 'admin-player-meta';
        meta.textContent = `${Number(player.credits).toLocaleString('hu-HU')} zseton`;
        button.append(identity, meta);
        if (player.creditRequested || player.resetRequested || player.isBanned) {
            const alert = document.createElement('span');
            alert.className = 'admin-player-alert';
            const labels = [];
            if (player.creditRequested) labels.push('SEGÍTSÉG');
            if (player.resetRequested) labels.push('JELSZÓ');
            if (player.isBanned) labels.push('TILTVA');
            alert.textContent = labels.join(' · ');
            button.append(alert);
        }
        button.addEventListener('click', () => showProfile(player.id));
        playerList.append(button);
    });
}

function renderTableCounts(counts) {
    tableCounts.replaceChildren();
    if (!Array.isArray(counts)) {
        const unavailable = document.createElement('p');
        unavailable.className = 'admin-empty';
        unavailable.textContent = 'Az asztalstatisztika nem érhető el.';
        tableCounts.append(unavailable);
        return;
    }

    counts.forEach((item) => {
        const stat = document.createElement('div');
        stat.className = 'admin-table-stat';
        const game = document.createElement('span');
        game.textContent = item.game;
        const online = document.createElement('strong');
        online.textContent = `${Number(item.tablesOnline) || 0} online`;
        stat.append(game, online);
        tableCounts.append(stat);
    });
}

async function refreshPlayers() {
    refreshButton.disabled = true;
    try {
        const result = await requestJson('/api/admin/players');
        playerCount.textContent = `${result.playerCount} online`;
        renderTableCounts(result.tableCounts);
        renderPlayers(result.players);
        setMessage('A játékoslista frissítve.');
        if (selectedPlayerId !== null && result.players.some((player) => player.id === selectedPlayerId)) {
            await showProfile(selectedPlayerId);
        } else if (selectedPlayerId !== null) {
            selectedPlayerId = null;
            profileDetails.hidden = true;
            profileEmpty.hidden = false;
        }
    } catch (error) {
        setMessage(error.message, 'error');
        playerList.replaceChildren();
        playerCount.textContent = '— online';
        renderTableCounts(null);
    } finally {
        refreshButton.disabled = false;
    }
}

refreshButton.addEventListener('click', refreshPlayers);
creditForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (selectedPlayerId === null) return;
    const amount = Number(new FormData(creditForm).get('amount'));
    try {
        const result = await requestJson(`/api/admin/players/${selectedPlayerId}/credits`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ amount })
        });
        creditForm.reset();
        setMessage(`Jóváírva. Új egyenleg: ${Number(result.credits).toLocaleString('hu-HU')} zseton.`);
        await refreshPlayers();
    } catch (error) {
        setMessage(error.message, 'error');
    }
});

debitForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (selectedPlayerId === null) return;
    const amount = Number(new FormData(debitForm).get('amount'));
    try {
        const result = await requestJson(`/api/admin/players/${selectedPlayerId}/debit-credits`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ amount })
        });
        debitForm.reset();
        setMessage(`Levonva. Új egyenleg: ${Number(result.credits).toLocaleString('hu-HU')} zseton.`);
        await refreshPlayers();
    } catch (error) {
        setMessage(error.message, 'error');
    }
});

passwordResetForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (selectedPlayerId === null) return;
    const password = new FormData(passwordResetForm).get('password');
    try {
        await requestJson(`/api/admin/players/${selectedPlayerId}/password`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password })
        });
        passwordResetForm.reset();
        setMessage('Az új jelszó elmentve; a játékos korábbi munkamenetei kijelentkeztek.');
        await refreshPlayers();
    } catch (error) {
        setMessage(error.message, 'error');
    }
});

banPlayerButton.addEventListener('click', async () => {
    if (selectedPlayerId === null || selectedPlayerIsAdmin) return;
    const action = banPlayerButton.dataset.banned === 'true' ? 'unban' : 'ban';
    if (action === 'ban' && !window.confirm('Biztosan kitiltod ezt a játékost? A fiókja kijelentkezik, és nem tud belépni.')) {
        return;
    }
    banPlayerButton.disabled = true;
    try {
        await requestJson(`/api/admin/players/${selectedPlayerId}/${action}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
        setMessage(action === 'ban' ? 'A játékos kitiltva; minden munkamenete lezárult.' : 'A kitiltás feloldva.');
        await refreshPlayers();
    } catch (error) {
        setMessage(error.message, 'error');
        banPlayerButton.disabled = false;
    }
});

resolveCreditRequest.addEventListener('click', async () => {
    if (selectedPlayerId === null) return;
    try {
        await requestJson(`/api/admin/players/${selectedPlayerId}/resolve-credit-request`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
        setMessage('A segítségkérés lezárva.');
        await refreshPlayers();
    } catch (error) {
        setMessage(error.message, 'error');
    }
});

refreshPlayers();
window.setInterval(refreshPlayers, 10000);
