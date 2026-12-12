const requestItems = document.getElementById('request-items');
const emptyItem = document.getElementById('empty-request-item');
const totalForms = document.getElementById('id_items-TOTAL_FORMS');
const addItem = document.getElementById('add-request-item');
const revisionDemand = document.getElementById('revision-demand');
const calculatedDemand = revisionDemand ? JSON.parse(revisionDemand.textContent) : null;

function showRevisionDestination(item) {
    const medicine = item.querySelector('[data-revision-medicine] select').value;
    const quantity = Number(item.querySelector('[data-revision-quantity] input').value);
    const deleted = item.querySelector('.request-delete input').checked;
    const calculated = calculatedDemand[medicine] ?? 0;
    const complete = Boolean(medicine) && Number.isInteger(quantity) && quantity > 0 && !deleted;
    const extra = complete ? Math.max(0, quantity - calculated) : 0;
    const destination = item.querySelector('[data-revision-destination]');
    const branch = destination.querySelector('select');
    const summary = item.querySelector('[data-revision-summary]');

    destination.hidden = extra === 0 && !destination.querySelector('.errorlist');
    branch.disabled = destination.hidden;
    branch.required = extra > 0;
    summary.hidden = !complete;
    summary.textContent = extra
        ? `За заявками потрібно ${calculated} упак. Обери аптеку для додаткової кількості (${extra} упак.).`
        : `За заявками потрібно ${calculated} упак.`;
}

if (requestItems && calculatedDemand) {
    requestItems.querySelectorAll('.revision-item').forEach(showRevisionDestination);
    requestItems.addEventListener('input', (event) => {
        const item = event.target.closest('.revision-item');
        if (item) {
            showRevisionDestination(item);
        }
    });
}

if (addItem && requestItems && emptyItem && totalForms) {
    addItem.hidden = false;
    addItem.addEventListener('click', () => {
        const index = Number(totalForms.value);
        requestItems.insertAdjacentHTML('beforeend', emptyItem.innerHTML.replaceAll('__prefix__', String(index)));
        totalForms.value = String(index + 1);
        const item = requestItems.lastElementChild;
        if (calculatedDemand) {
            showRevisionDestination(item);
        }
        item.querySelector('select')?.focus();
    });
}
