// settings.js do gateway de borda do Grupo 1 (Sprint 1 + Sprint 2).
// Uso no notebook (sem Docker): copie para ~/.node-red/settings.js (faça backup do original).
// Docker: já é montado em /data/settings.js pelo docker-compose.yml.
const path = require("path");

// Outbox SQLite (Sprint 2) usa o módulo nativo node:sqlite -> Node.js >= 22.13.
// Se não existir, o Node-RED sobe normalmente e o nó da outbox avisa em vermelho.
let sqlite = null;
try {
    process.removeAllListeners("warning");      // esconde o aviso "ExperimentalWarning: SQLite"
    sqlite = require("node:sqlite");
} catch (e) {
    console.warn("[grupo1] node:sqlite indisponível (" + process.version + "). Use Node.js 22.13+ para a outbox.");
}

// Por padrão o Node-RED só atende o próprio notebook (editor, /ws e /replay/s7 ficam fora da rede).
// Para liberar na rede da bancada: NODE_RED_HOST=0.0.0.0 E defina NODE_RED_ADMIN_HASH.
const uiHost = process.env.NODE_RED_HOST || "127.0.0.1";
// Senha do editor: gere o hash com `node-red admin hash-pw` e coloque em NODE_RED_ADMIN_HASH.
const adminHash = process.env.NODE_RED_ADMIN_HASH || "";
if (uiHost !== "127.0.0.1" && !adminHash) {
    console.warn("[grupo1] ATENÇÃO: Node-RED exposto na rede SEM senha no editor.");
}

module.exports = {
    uiHost: uiHost,
    ...(adminHash ? { adminAuth: { type: "credentials", users: [
        { username: process.env.NODE_RED_ADMIN_USER || "grupo1", password: adminHash, permissions: "*" }] } } : {}),
    flowFile: "flows.json",
    uiPort: process.env.PORT || 1880,
    // Chave para criptografar as credenciais (usuário/senha do HiveMQ) em flows_cred.json
    credentialSecret: process.env.NODE_RED_CREDENTIAL_SECRET || "troque-esta-chave-grupo1",

    // Sprint 1: o buffer offline do fluxo antigo usa o store "file" (sobrevive a reinício).
    contextStorage: {
        default: { module: "memory" },
        file:    { module: "localfilesystem", config: { flushInterval: 5 } }
    },

    // Sprint 2: objetos disponíveis nos nós function via global.get(...)
    functionGlobalContext: {
        sqlite: sqlite,
        outboxPath:  process.env.OUTBOX_PATH  || path.join(__dirname, "outbox_n2.sqlite"),
        captureFile: process.env.CAPTURE_FILE || path.join(__dirname, "captures", "captura-n2.jsonl")
    },

    logging: { console: { level: "info", metrics: false, audit: false } },
    functionExternalModules: false
};
