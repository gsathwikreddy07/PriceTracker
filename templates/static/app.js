document.querySelectorAll('[data-open]').forEach(button => {
    button.addEventListener('click', () => document.getElementById(button.dataset.open).showModal());
});
document.querySelectorAll('[data-close]').forEach(button => {
    button.addEventListener('click', () => button.closest('dialog').close());
});
document.querySelectorAll('form').forEach(form => {
    form.addEventListener('submit', event => {
        if (form.dataset.confirm && !confirm(form.dataset.confirm)) {
            event.preventDefault();
            return;
        }
        if (form.dataset.busy && event.submitter) {
            event.submitter.disabled = true;
            event.submitter.textContent = 'Checking…';
        }
    });
});
window.addEventListener('pageshow', event => {
    if (event.persisted) location.reload();
});
const urlField = document.querySelector('[name=product_url]');
urlField?.addEventListener('input', () => {
    document.querySelector('#unit').textContent = /^https:\/\/(www\.)?amazon\.com\//i.test(urlField.value) ? 'USD $' : 'INR ₹';
});
const theme = document.querySelector('#theme');
if (theme) {
    theme.value = document.documentElement.dataset.theme;
    theme.onchange = () => {
        document.documentElement.dataset.theme = theme.value;
        localStorage.setItem('theme', theme.value);
    };
}
const search = document.querySelector('#search');
if (search) {
    const filter = document.querySelector('#filter');
    const sort = document.querySelector('#sort');
    const list = document.querySelector('#products');
    const cards = Array.from(list.children);
    function update() {
        const term = search.value.trim().toLowerCase();
        const ordered = cards.slice();
        if (sort.value === 'name') ordered.sort((a,b) => a.dataset.name.localeCompare(b.dataset.name));
        if (sort.value === 'gap') ordered.sort((a,b) => Number(a.dataset.gap) - Number(b.dataset.gap));
        for (const card of ordered) {
            card.hidden = !card.dataset.name.toLowerCase().includes(term) ||
                (filter.value !== 'all' && !card.dataset.state.split(' ').includes(filter.value));
            list.append(card);
        }
        document.querySelector('#empty').hidden = cards.some(card => !card.hidden);
    }
    const saved = sessionStorage.getItem('tracker-controls');
    sessionStorage.removeItem('tracker-controls');
    if (saved) {
        [search.value, filter.value, sort.value] = JSON.parse(saved);
    }
    update();
    list.addEventListener('submit', event => {
        if (!event.defaultPrevented) {
            sessionStorage.setItem('tracker-controls', JSON.stringify([search.value, filter.value, sort.value]));
        }
    });
    for (const control of [search,filter,sort]) control.addEventListener('input', update);
}
if (urlField?.value) {
    urlField.dispatchEvent(new Event('input'));
    document.querySelector('#add').showModal();
    history.replaceState(null, '', '/index');
}
if (document.querySelector('#admin-tabs')) {
    function showAdminTab() {
        const target = ['#trackers', '#failures'].includes(location.hash) ? location.hash : '#users';
        for (const link of document.querySelectorAll('#admin-tabs a')) {
            document.querySelector(link.hash).hidden = link.hash !== target;
            if (link.hash === target) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        }
    }
    showAdminTab();
    window.addEventListener('hashchange', showAdminTab);
    for (const section of document.querySelectorAll('#users,#trackers')) {
        const input = section.querySelector('input[type=search]');
        const status = section.querySelector('select');
        function filterRows() {
            const rows = Array.from(section.querySelectorAll('tbody tr'));
            for (const row of rows) {
                const matches = input.dataset.owner
                    ? row.dataset.owner === input.dataset.owner
                    : row.textContent.toLowerCase().includes(input.value.toLowerCase());
                row.hidden = !matches || (status.value !== '' && row.dataset.state !== status.value);
            }
            section.querySelector('.no-results').hidden = rows.some(row => !row.hidden);
        }
        input.oninput = () => {
            delete input.dataset.owner;
            filterRows();
        };
        status.onchange = filterRows;
        filterRows();
    }
    for (const button of document.querySelectorAll('[data-user]')) {
        button.onclick = () => {
            const searchBox = document.querySelector('#trackers input[type=search]');
            document.querySelector('#trackers select').value = '';
            searchBox.value = button.dataset.user;
            searchBox.dataset.owner = button.dataset.user;
            document.querySelector('#trackers select').dispatchEvent(new Event('change'));
            location.hash = 'trackers';
        };
    }
}
