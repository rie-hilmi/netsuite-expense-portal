/**
 * Expense Portal – tell the portal when a portal-created expense report is deleted.
 *
 * Deploy on: Expense Report. Event: Delete (the script ignores other events).
 *
 * When an expense report created by the portal (external ID starts with EXPPORTAL-)
 * is deleted in NetSuite, the portal clears the NetSuite internal ID and asks the
 * approver to reject the report. The employee corrects it, and after approval the
 * portal creates a new transaction.
 *
 * Every call is written to the Expense Portal Integration Log custom record
 * (exp_portal_log_lib.js, same File Cabinet folder). Errors are logged and never
 * block the deletion. Governance: about 14 units.
 *
 * Script parameter (on the deployment):
 *   custscript_exp_portal_deleted_url  Free-Form Text  e.g. https://expenses.example.com/api/v1/netsuite/expense-report-deleted/
 * API Secret (Setup > Company > API Secrets), allowed for this script:
 *   custsecret_exp_portal_inbound_token  – the same value as NETSUITE_INBOUND_TOKEN in the portal
 *
 * @NApiVersion 2.1
 * @NScriptType UserEventScript
 */
define(['N/https', 'N/runtime', 'N/log', './exp_portal_log_lib'], (https, runtime, log, portalLog) => {
    const EXTERNAL_ID_PREFIX = 'EXPPORTAL-';

    const afterSubmit = (context) => {
        if (context.type !== context.UserEventType.DELETE) return;
        try {
            const old = context.oldRecord;
            const externalId = String(old.getValue({ fieldId: 'externalid' }) || '');
            if (!externalId.startsWith(EXTERNAL_ID_PREFIX)) return;   // not created by the portal

            const url = runtime.getCurrentScript().getParameter({ name: 'custscript_exp_portal_deleted_url' });
            if (!url) {
                log.audit('Expense Portal', 'custscript_exp_portal_deleted_url is not set; skipping');
                return;
            }
            const user = runtime.getCurrentUser();
            portalLog.post({
                activity: 'Expense report deleted: notify portal',
                url,
                body: {
                    ns_internal_id: String(old.id),
                    external_id: externalId,
                    deleted_by: user && user.name ? `${user.name} (${user.id})` : '',
                },
                headers: {
                    Authorization: https.createSecureString({ input: 'Api-Key {custsecret_exp_portal_inbound_token}' }),
                },
                recordType: 'expensereport',
                recordId: old.id,
            });
        } catch (e) {
            log.error('Expense Portal deletion notice failed', e);   // never block the deletion
        }
    };

    return { afterSubmit };
});
