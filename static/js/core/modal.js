// ── Modal ─────────────────────────────────────────────────────────────────────
const REDUCED = window.matchMedia('(prefers-reduced-motion: reduce)');

function closeActiveModal(m) {
    if (!m.classList.contains('active')) return;
    if (REDUCED.matches || !m.animate) { m.classList.remove('active'); return; }
    const content = m.querySelector('.modal-content');
    // fill:forwards tient l'état final jusque dans done() : sans cela, l'animation
    // WAAPI relâchée retombait une frame sur le style de base (opacité 1, fond
    // plein) avant que .active ne soit retiré — le clignotement de fermeture.
    const anims = [
        m.animate(
            [{ background: 'rgba(0,0,0,0.65)' }, { background: 'rgba(0,0,0,0)' }],
            { duration: 180, easing: 'ease-in', fill: 'forwards' }
        )
    ];
    if (content) {
        anims.push(content.animate(
            [
                { opacity: 1, transform: 'scale(1) translateY(0)' },
                { opacity: 0, transform: 'scale(0.96) translateY(6px)' }
            ],
            { duration: 160, easing: 'cubic-bezier(0.4, 0, 1, 1)', fill: 'forwards' }
        ));
    }
    const done = () => {
        m.classList.remove('active');
        anims.forEach(a => a.cancel());
    };
    Promise.all(anims.map(a => a.finished)).then(done).catch(done);
}

function closeModal(id) { closeActiveModal(document.getElementById(id)); }

document.addEventListener('click', e => {
    if (e.target.classList.contains('modal')) closeActiveModal(e.target);
});
document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
        document.querySelectorAll('.modal.active').forEach(closeActiveModal);
    }
});
