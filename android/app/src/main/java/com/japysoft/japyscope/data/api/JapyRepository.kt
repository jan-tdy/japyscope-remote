package com.japysoft.japyscope.data.api

import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder

/** Typed wrapper around [ApiClient]'s raw JSON calls -- one instance per connected device,
 * sharing that device's [ApiClient] (and so its login session). */
class JapyRepository(private val api: ApiClient) {

    /** For downloads that bypass this class's own HTTP client (DownloadManager), which need the
     * session cookie attached by hand -- see [ApiClient.cookieHeader]. */
    val baseUrl: String get() = api.baseUrl
    fun cookieHeader(): String? = api.cookieHeader()

    /** Set by the host screen to return to login when the device says the session is gone. */
    var onSessionExpired: (() -> Unit)?
        get() = api.onSessionExpired
        set(value) { api.onSessionExpired = value }

    suspend fun login(code: String): ApiResult<Unit> = api.login(code)
    suspend fun logout(): ApiResult<Unit> = api.logout()
    suspend fun isAuthenticated(): Boolean? = api.isAuthenticated()

    suspend fun fetchStatus(): ApiResult<MountStatus> = api.get("/api/v1/status").map(MountStatus::fromJson)

    suspend fun setLiveView(start: Boolean): ApiResult<MountStatus> =
        api.postJson("/api/v1/status", JSONObject().put("action", if (start) "start" else "stop"))
            .map(MountStatus::fromJson)

    suspend fun fetchCatalogs(): ApiResult<List<Catalog>> =
        api.get("/api/v1/catalog").map { json ->
            val array = json.optJSONArrayOrEmpty("catalogs")
            buildList { for (i in 0 until array.length()) add(Catalog.fromJson(array.getJSONObject(i))) }
        }

    suspend fun createCatalog(name: String): ApiResult<Catalog> =
        api.postJson("/api/v1/catalog", JSONObject().put("name", name)).map(Catalog::fromJson)

    suspend fun renameCatalog(catalogId: Int, name: String): ApiResult<Unit> =
        api.postJson("/api/v1/catalog/$catalogId/rename", JSONObject().put("name", name)).map { }

    suspend fun deleteCatalog(catalogId: Int): ApiResult<Unit> =
        api.postEmpty("/api/v1/catalog/$catalogId/delete").map { }

    suspend fun addItem(
        catalogId: Int, name: String, ra: String, dec: String, type: String, note: String,
    ): ApiResult<CatalogItem> = api.postJson(
        "/api/v1/catalog/$catalogId/items",
        JSONObject().put("name", name).put("ra", ra).put("dec", dec).put("type", type).put("note", note),
    ).map(CatalogItem::fromJson)

    suspend fun editItem(
        itemId: Int, name: String, ra: String, dec: String, type: String, note: String,
    ): ApiResult<CatalogItem> = api.postJson(
        "/api/v1/catalog/items/$itemId/edit",
        JSONObject().put("name", name).put("ra", ra).put("dec", dec).put("type", type).put("note", note),
    ).map(CatalogItem::fromJson)

    suspend fun deleteItem(itemId: Int): ApiResult<Unit> =
        api.postEmpty("/api/v1/catalog/items/$itemId/delete").map { }

    /** Resolves [name] to RA/Dec via the device's CDS Sesame lookup (webui/routes/catalog.py's
     * `_catalog_lookup`), for prefilling the add/edit object dialog. */
    suspend fun lookupObject(name: String): ApiResult<LookupResult> =
        api.get("/api/v1/catalog/lookup?name=" + URLEncoder.encode(name, "UTF-8")).map(LookupResult::fromJson)

    suspend fun importCsv(catalogId: Int, fileName: String, bytes: ByteArray, merge: Boolean = false): ApiResult<CsvImportResult> =
        api.postMultipartFile(
            "/api/v1/catalog/$catalogId/import", "file", fileName, bytes,
            extraFields = if (merge) mapOf("merge" to "1") else emptyMap(),
        ).map {
            CsvImportResult(
                count = if (merge) it.optInt("inserted", 0) + it.optInt("updated", 0) else it.optInt("imported", 0),
                // e.g. "Nothing imported: the CSV contains no objects." -- the call still succeeds.
                warning = it.optString("warning", "").ifBlank { null },
            )
        }

    suspend fun fetchConnectors(): ApiResult<VisualAstroState> =
        api.get("/api/v1/connectors").map(VisualAstroState::fromJson)

    suspend fun startVisualAstroPairing(): ApiResult<Pair<String, Int>> =
        api.postEmpty("/api/v1/connectors/visual-astro/start")
            .map { it.getString("code") to it.optInt("remaining", 0) }

    suspend fun pollVisualAstroPairing(): ApiResult<String> =
        api.postEmpty("/api/v1/connectors/visual-astro/poll").map { it.getString("status") }

    suspend fun disconnectVisualAstro(): ApiResult<Unit> =
        api.postEmpty("/api/v1/connectors/visual-astro/disconnect").map { }

    suspend fun fetchSettings(): ApiResult<AppSettings> = api.get("/api/v1/settings").map(AppSettings::fromJson)

    /** On validation failure [ApiClient] joins the device's one-message-per-field report into
     * [ApiResult.Failure.message]. */
    suspend fun saveSettings(settings: AppSettings, baseline: AppSettings? = null): ApiResult<Unit> =
        api.postJson("/api/v1/settings", settings.toJsonPayload(baseline)).map { }

    suspend fun fetchFatalAlert(): ApiResult<FatalAlert?> = api.get("/api/v1/alerts").map(FatalAlert::fromJson)

    suspend fun dismissFatalAlert(id: String): ApiResult<Unit> =
        api.postJson("/api/v1/alerts/dismiss", JSONObject().put("id", id)).map { }

    suspend fun fetchUpdateStatus(): ApiResult<UpdateStatus> = api.get("/api/v1/update/status").map(UpdateStatus::fromJson)

    /** [scope] holds device-side steps only: "apt" and/or "fw". */
    suspend fun startUpdate(scope: List<String>): ApiResult<String> {
        val payload = JSONObject().put("action", "update-now").put("scope", JSONArray(scope))
        return api.postJson("/api/v1/system", payload).map { it.optString("message", "Update started.") }
    }

    suspend fun fetchSystem(): ApiResult<SystemState> = api.get("/api/v1/system").map(SystemState::fromJson)

    suspend fun runSystemAction(action: String, params: Map<String, String> = emptyMap()): ApiResult<String> {
        val payload = JSONObject().put("action", action)
        for ((key, value) in params) payload.put(key, value)
        return api.postJson("/api/v1/system", payload).map { it.optString("message", "Done.") }
    }

    suspend fun fetchDiagnostics(unit: String, lines: Int): ApiResult<Diagnostics> =
        api.get("/api/v1/diagnostics?unit=$unit&lines=$lines").map(Diagnostics::fromJson)

    /** [includeOfficialScripts] makes the device list the official scripts over the network
     * (slow offline), so only the Official scripts screen asks for it. */
    suspend fun fetchControls(includeOfficialScripts: Boolean = false): ApiResult<ControlsState> =
        if (includeOfficialScripts) api.get("/api/v1/controls?scripts=official", slow = true).map(ControlsState::fromJson)
        else api.get("/api/v1/controls").map(ControlsState::fromJson)

    suspend fun runControlsAction(action: String, params: Map<String, String> = emptyMap()): ApiResult<ControlsState> {
        val payload = JSONObject().put("action", action)
        for ((key, value) in params) payload.put(key, value)
        return api.postJson("/api/v1/controls", payload).map(ControlsState::fromJson)
    }
}

/** Outcome of a catalog CSV import: objects written, plus the server's warning when it has one. */
data class CsvImportResult(val count: Int, val warning: String?)
