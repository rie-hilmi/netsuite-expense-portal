/**
 * Expense Portal – shared logging for calls NetSuite makes to the portal.
 *
 * Writes one "Expense Portal Integration Log" record (customrecord_exp_portal_log,
 * see objects/customrecord_exp_portal_log.xml) per call: date/time, direction, activity,
 * endpoint, record id, payload and response. Logging never throws, so a logging
 * problem cannot block the business transaction. Governance: about 4 units per log record.
 *
 * Usage:
 *   const resp = logLib.post({ activity, url, body, headers, recordType, recordId, portalRecordId });
 *
 * @NApiVersion 2.1
 * @NModuleScope SameAccount
 */
define(['N/https', 'N/record', 'N/log'], (https, record, log) => {
    const RECORD_TYPE = 'customrecord_exp_portal_log';
    const MAX_CLOB = 100000;
    const MAX_TEXT = 300;
    const MAX_TEXTAREA = 3900;

    const cut = (value, max) => (value == null ? '' : String(value)).slice(0, max);

    /** Write one log record. Returns its id, or null if logging failed. */
    const write = (entry) => {
        try {
            const rec = record.create({ type: RECORD_TYPE });
            const set = (fieldId, value) => {
                if (value !== undefined && value !== null && value !== '') rec.setValue({ fieldId, value });
            };
            set('custrecord_epl_datetime', entry.datetime || new Date());
            set('custrecord_epl_direction', 'NetSuite → Portal');
            set('custrecord_epl_activity', cut(entry.activity, MAX_TEXT));
            set('custrecord_epl_method', cut(entry.method || 'POST', MAX_TEXT));
            set('custrecord_epl_endpoint', cut(entry.endpoint, MAX_TEXTAREA));
            set('custrecord_epl_record_type', cut(entry.recordType, MAX_TEXT));
            set('custrecord_epl_record_id', cut(entry.recordId, MAX_TEXT));
            set('custrecord_epl_portal_record_id', cut(entry.portalRecordId, MAX_TEXT));
            set('custrecord_epl_payload', cut(typeof entry.payload === 'string' ? entry.payload
                : JSON.stringify(entry.payload), MAX_CLOB));
            if (entry.responseCode !== undefined && entry.responseCode !== null) {
                rec.setValue({ fieldId: 'custrecord_epl_response_code', value: Number(entry.responseCode) });
            }
            set('custrecord_epl_response_body', cut(entry.responseBody, MAX_CLOB));
            rec.setValue({ fieldId: 'custrecord_epl_success', value: entry.success === true });
            set('custrecord_epl_error', cut(entry.error, MAX_TEXTAREA));
            if (entry.durationMs !== undefined) {
                rec.setValue({ fieldId: 'custrecord_epl_duration_ms', value: Math.round(entry.durationMs) });
            }
            return rec.save({ ignoreMandatoryFields: true });
        } catch (e) {
            log.error('Expense Portal log write failed', e);
            return null;
        }
    };

    /**
     * POST JSON to the portal and log the call. Never throws; returns the
     * https.ClientResponse, or null if the request could not be sent.
     * `headers` may contain https.SecureString values (they are never logged).
     */
    const post = ({ activity, url, body, headers, recordType, recordId, portalRecordId }) => {
        const started = Date.now();
        const payload = JSON.stringify(body);
        let resp = null;
        let error = '';
        try {
            resp = https.post({
                url,
                body: payload,
                headers: Object.assign({ 'Content-Type': 'application/json' }, headers || {}),
            });
            if (resp.code >= 300) error = `HTTP ${resp.code}`;
        } catch (e) {
            error = e.message || String(e);
        }
        let parsed = null;
        try { parsed = resp ? JSON.parse(resp.body) : null; } catch (e) { /* not JSON */ }
        write({
            activity, endpoint: url, method: 'POST', payload, recordType, recordId,
            portalRecordId: portalRecordId || (parsed && parsed.id) || '',
            responseCode: resp ? resp.code : null,
            responseBody: resp ? resp.body : '',
            success: !!resp && resp.code < 300,
            error,
            durationMs: Date.now() - started,
        });
        if (error) log.error(`Expense Portal: ${activity} failed`, `${recordType} ${recordId}: ${error}`);
        return resp;
    };

    return { write, post };
});
