/**
 * Expense Portal – receipt upload RESTlet.
 *
 * Saves a base64 encoded receipt to the File Cabinet and attaches it to the
 * expense report created by the portal. REST Web Services cannot create
 * File Cabinet files, which is why this RESTlet exists.
 *
 * Deploy with script parameter:
 *   custscript_exp_portal_folder  (Integer) – internal ID of the receipts folder
 *
 * Request body: { expenseReportId, fileName, contents (base64) }
 * Response:     { fileId }
 *
 * @NApiVersion 2.1
 * @NScriptType Restlet
 */
define(['N/file', 'N/record', 'N/runtime', 'N/error'], (file, record, runtime, error) => {
    const FILE_TYPES = {
        pdf: file.Type.PDF,
        png: file.Type.PNGIMAGE,
        jpg: file.Type.JPGIMAGE,
        jpeg: file.Type.JPGIMAGE,
    };

    const post = (body) => {
        const { expenseReportId, fileName, contents } = body || {};
        if (!expenseReportId || !fileName || !contents) {
            throw error.create({ name: 'MISSING_PARAMETER', message: 'expenseReportId, fileName and contents are required' });
        }
        const folderId = runtime.getCurrentScript().getParameter({ name: 'custscript_exp_portal_folder' });
        if (!folderId) {
            throw error.create({ name: 'CONFIG_ERROR', message: 'Receipts folder parameter is not set on the deployment' });
        }
        const ext = String(fileName).split('.').pop().toLowerCase();
        const fileType = FILE_TYPES[ext];
        if (!fileType) {
            throw error.create({ name: 'UNSUPPORTED_FILE', message: `Unsupported file type: ${ext}` });
        }
        const safeName = String(fileName).replace(/[^\w.\-]/g, '_').slice(0, 199);

        const fileId = file.create({
            name: safeName,
            fileType,
            contents,           // binary types are passed base64 encoded
            folder: Number(folderId),
            isOnline: false,
        }).save();

        record.attach({
            record: { type: 'file', id: fileId },
            to: { type: record.Type.EXPENSE_REPORT, id: Number(expenseReportId) },
        });

        return { fileId: String(fileId) };
    };

    return { post };
});
