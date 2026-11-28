/**
 * Expense Portal – report payment status back to the portal.
 *
 * Deploy on: Bill Payment (vendorpayment). Expense reports are reimbursed with a
 * bill payment to the employee, either one at a time or through Pay Bills.
 *
 * After a payment is created, edited (including void) or deleted, this script:
 *   1. collects the transactions the payment applies to, now and before the change;
 *   2. keeps only expense reports that were created by the portal (externalid prefix);
 *   3. reads each one's current status with SuiteQL;
 *   4. POSTs { status: 'paid' | 'approved', ... } to the portal endpoint
 *      /api/v1/netsuite/expense-report-status/.
 * The portal endpoint is idempotent, so re-sending the same status is harmless.
 *
 * Script parameters (on the deployment):
 *   custscript_exp_portal_status_url  Free-Form Text  e.g. https://expenses.example.com/api/v1/netsuite/expense-report-status/
 * API Secret (Setup > Company > API Secrets), allowed for this script:
 *   custsecret_exp_portal_inbound_token  – the same value as NETSUITE_INBOUND_TOKEN in the portal
 *
 * Every call is written to the Expense Portal Integration Log custom record
 * (exp_portal_log_lib.js). Failures are logged and never block saving the payment.
 * Governance: about 14 units per expense report on the payment (10 HTTP + 4 log), plus 10 for the query.
 * Upload exp_portal_log_lib.js to the same File Cabinet folder as this script.
 *
 * Verify in a sandbox: the apply sublist field ids ('apply', 'doc') and the
 * expense report status code 'I' (Paid In Full) used below are the standard ones,
 * but confirm them in your account's Records Browser.
 *
 * @NApiVersion 2.1
 * @NScriptType UserEventScript
 */
define(['N/https', 'N/query', 'N/runtime', 'N/log', './exp_portal_log_lib'], (https, query, runtime, log, portalLog) => {
    const EXTERNAL_ID_PREFIX = 'EXPPORTAL-';
    const PAID_STATUS_CODE = 'I'; // Expense Report: Paid In Full

    const appliedDocIds = (rec) => {
        const ids = new Set();
        if (!rec) return ids;
        const count = rec.getLineCount({ sublistId: 'apply' });
        for (let line = 0; line < count; line += 1) {
            const applied = rec.getSublistValue({ sublistId: 'apply', fieldId: 'apply', line });
            if (applied === true || applied === 'T') {
                const doc = rec.getSublistValue({ sublistId: 'apply', fieldId: 'doc', line });
                if (doc) ids.add(String(doc));
            }
        }
        return ids;
    };

    const isoDate = (value) => {
        const d = value instanceof Date ? value : new Date(value);
        const pad = (n) => String(n).padStart(2, '0');
        return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    };

    const portalExpenseReports = (ids) => {
        if (!ids.length) return [];
        // ids are internal ids read from the record, but keep the query parameterised anyway
        const placeholders = ids.map(() => '?').join(',');
        return query.runSuiteQL({
            query: `SELECT id, externalid, status, BUILTIN.DF(status) AS status_text
                      FROM transaction
                     WHERE type = 'ExpRept' AND id IN (${placeholders}) AND externalid LIKE ?`,
            params: [...ids, `${EXTERNAL_ID_PREFIX}%`],
        }).asMappedResults();
    };

    const afterSubmit = (context) => {
        const { type, UserEventType } = context;
        if (![UserEventType.CREATE, UserEventType.EDIT, UserEventType.PAYBILLS, UserEventType.DELETE,
              UserEventType.XEDIT].includes(type)) {
            return;
        }
        try {
            const script = runtime.getCurrentScript();
            const url = script.getParameter({ name: 'custscript_exp_portal_status_url' });
            if (!url) {
                log.audit('Expense Portal', 'custscript_exp_portal_status_url is not set; skipping');
                return;
            }
            const payment = type === UserEventType.DELETE ? null : context.newRecord;
            // Before and after: covers new payments, removed applications, voids and deletes.
            const ids = [...new Set([...appliedDocIds(context.oldRecord), ...appliedDocIds(payment)])];
            const reports = portalExpenseReports(ids);
            if (!reports.length) return;

            const voided = payment && (payment.getValue({ fieldId: 'voided' }) === true
                                       || payment.getValue({ fieldId: 'voided' }) === 'T');
            const paymentRef = payment ? (payment.getValue({ fieldId: 'tranid' }) || String(payment.id)) : '';
            const paymentDate = payment ? isoDate(payment.getValue({ fieldId: 'trandate' })) : null;
            const authHeader = https.createSecureString({ input: 'Api-Key {custsecret_exp_portal_inbound_token}' });

            reports.forEach((er) => {
                const paid = er.status === PAID_STATUS_CODE || /Paid In Full$/.test(er.status_text || '');
                const body = {
                    ns_internal_id: String(er.id),
                    external_id: er.externalid,
                    status: paid && !voided ? 'paid' : 'approved',
                    // NetSuite may still read 'Paid In Full' while the void is being saved
                    ns_status: voided ? 'Payment voided' : String(er.status_text || '').replace(/^.*:\s*/, ''),
                };
                if (body.status === 'paid') {
                    body.paid_date = paymentDate;
                    body.payment_reference = paymentRef;
                }
                // Logged to customrecord_exp_portal_log; never throws.
                portalLog.post({
                    activity: body.status === 'paid' ? 'Payment status to portal: Paid'
                        : 'Payment status to portal: back to Approved',
                    url,
                    body,
                    headers: { Authorization: authHeader },
                    recordType: 'expensereport',
                    recordId: er.id,
                });
            });
        } catch (e) {
            // Never block the payment because the portal is unreachable.
            log.error('Expense Portal payment sync error', e);
        }
    };

    return { afterSubmit };
});
