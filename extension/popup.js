async function prepare() {
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    if (!tab?.url) return;
    const url = new URL(tab.url);
    if (url.protocol !== 'https:' || url.username || url.port) return;
    const host = url.hostname.replace(/^www\./, '');
    const asin = url.pathname.match(/\/(?:dp|gp\/product|gp\/aw\/d)\/([A-Z0-9]{10})(?:\/|$)/i);
    if (['amazon.in', 'amazon.com'].includes(host) && asin) {
        url.pathname = '/dp/' + asin[1];
        url.search = '';
    } else if (host === 'flipkart.com' && url.pathname.includes('/p/')) {
        const pid = url.searchParams.get('pid');
        url.search = pid ? new URLSearchParams({pid}).toString() : '';
    } else return;
    url.hash = '';
    const destination = new URL('http://localhost:5001/index');
    destination.searchParams.set('listing', url.href);
    document.querySelector('#status').textContent = tab.title || host;
    const button = document.querySelector('button');
    button.hidden = false;
    button.onclick = () => chrome.tabs.create({url: destination.href});
}
prepare();
