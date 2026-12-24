// Skip unchanged content: send the hash of what an element currently shows.
// The server answers 204 (htmx then swaps nothing) if it did not change.
document.addEventListener('htmx:configRequest', function (evt) {
    const hash = evt.detail.target.dataset.contentHash;
    if (evt.detail.verb === 'get' && hash) {
        evt.detail.headers['X-Content-Hash'] = hash;
    }
});

document.addEventListener('htmx:afterSwap', function (evt) {
    const hash = evt.detail.xhr.getResponseHeader('X-Content-Hash');
    if (hash) {
        evt.detail.target.dataset.contentHash = hash;
    }
});

// Call refresh() every getDelay() milliseconds, but only while the tab is visible.
// getDelay() is re-evaluated each time; return Infinity to pause.
function startPolling(refresh, getDelay) {
    let last = Date.now();
    function check() {
        if (!document.hidden && Date.now() - last >= getDelay()) {
            last = Date.now();
            refresh();
        }
    }
    setInterval(check, 1000);
    document.addEventListener('visibilitychange', check);
}
