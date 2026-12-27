package com.japysoft.japyscope.data.api

import android.content.Context
import android.os.Handler
import android.os.Looper
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.Cookie
import okhttp3.CookieJar
import okhttp3.HttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Matches webui/security.py's ANDROID_API_HEADER / ANDROID_API_HEADER_VALUE. */
private const val APP_HEADER_NAME = "X-Japyscope-App"
private const val APP_HEADER_VALUE = "android"

private const val LOGIN_PATH = "/api/v1/login"

private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

sealed interface ApiResult<out T> {
    data class Success<T>(val value: T) : ApiResult<T>
    data class Failure(val message: String, val httpStatus: Int? = null) : ApiResult<Nothing>
}

/** Maps a success value; a body that doesn't have the expected shape becomes a Failure instead of a crash. */
inline fun <T, R> ApiResult<T>.map(transform: (T) -> R): ApiResult<R> = when (this) {
    is ApiResult.Success -> try {
        ApiResult.Success(transform(value))
    } catch (e: org.json.JSONException) {
        ApiResult.Failure("Unexpected response")
    } catch (e: NullPointerException) {
        ApiResult.Failure("Unexpected response")
    }
    is ApiResult.Failure -> this
}

private const val PREFS_NAME = "japyscope_session"

/** Cookie jar that survives the app process being killed and relaunched, so the session cookie
 * set by webui's login (now a long-lived, [Cookie.expiresAt]-bearing cookie -- see app.py's
 * `session.permanent`) keeps the user logged in across restarts. Persisted per device host with
 * plain [android.content.SharedPreferences], not [com.japysoft.japyscope.data.DeviceStore]'s
 * DataStore, since [CookieJar]'s callbacks are synchronous and DataStore's are not. Only cleared
 * by an explicit [clear] call (real logout, or a 401 from the device) -- never by this jar itself. */
private class PersistentCookieJar(context: Context, rawHost: String) : CookieJar {
    // OkHttp's HttpUrl.host has no brackets around an IPv6 literal, but a typed host may have them.
    private val host = unbracket(rawHost)
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val prefsKey = "cookies_$host"
    private val store = mutableMapOf<String, List<Cookie>>()

    init {
        prefs.getString(prefsKey, null)?.let { raw ->
            val cookies = deserialize(raw, host)
            if (cookies.isNotEmpty()) store[host] = cookies
        }
    }

    @Synchronized
    override fun saveFromResponse(url: HttpUrl, cookies: List<Cookie>) {
        store[url.host] = cookies
        if (url.host == host) persist(cookies)
    }

    @Synchronized
    override fun loadForRequest(url: HttpUrl): List<Cookie> = store[url.host] ?: emptyList()

    @Synchronized
    fun cookieHeader(forHost: String): String? =
        store[unbracket(forHost)]?.takeIf { it.isNotEmpty() }?.joinToString("; ") { "${it.name}=${it.value}" }

    @Synchronized
    fun clear() {
        store.clear()
        prefs.edit().remove(prefsKey).apply()
    }

    private fun persist(cookies: List<Cookie>) {
        if (cookies.isEmpty()) {
            prefs.edit().remove(prefsKey).apply()
            return
        }
        val array = JSONArray()
        for (cookie in cookies) array.put(cookieToJson(cookie))
        prefs.edit().putString(prefsKey, array.toString()).apply()
    }

    private fun deserialize(raw: String, fallbackHost: String): List<Cookie> = try {
        val array = JSONArray(raw)
        buildList { for (i in 0 until array.length()) add(cookieFromJson(array.getJSONObject(i), fallbackHost)) }
    } catch (e: Exception) {
        emptyList()
    }
}

private fun unbracket(host: String): String = host.removePrefix("[").removeSuffix("]")

private fun cookieToJson(cookie: Cookie): JSONObject = JSONObject()
    .put("name", cookie.name)
    .put("value", cookie.value)
    .put("domain", cookie.domain)
    .put("path", cookie.path)
    .put("expiresAt", cookie.expiresAt)
    .put("secure", cookie.secure)
    .put("httpOnly", cookie.httpOnly)
    .put("hostOnly", cookie.hostOnly)

private fun cookieFromJson(json: JSONObject, fallbackHost: String): Cookie {
    val builder = Cookie.Builder()
        .name(json.getString("name"))
        .value(json.getString("value"))
        .path(json.optString("path", "/"))
        .expiresAt(json.optLong("expiresAt", Long.MAX_VALUE))
    val domain = json.optString("domain", fallbackHost)
    if (json.optBoolean("hostOnly", true)) builder.hostOnlyDomain(domain) else builder.domain(domain)
    if (json.optBoolean("secure", false)) builder.secure()
    if (json.optBoolean("httpOnly", false)) builder.httpOnly()
    return builder.build()
}

/**
 * Talks to a JapyScope device's JSON API (the `/api/v1` routes under webui/routes/). One instance per
 * connected device; its cookie jar carries the login session for every call made through it.
 */
class ApiClient(context: Context, private val host: String, port: Int) {

    val baseUrl: String = "http://$host:$port"
    private val cookieJar = PersistentCookieJar(context.applicationContext, host)
    private val client = OkHttpClient.Builder()
        .cookieJar(cookieJar)
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()

    /** Called on the main thread when the device rejects an authenticated call with 401, i.e. the
     * login session is gone and the user has to log in again. */
    @Volatile
    var onSessionExpired: (() -> Unit)? = null

    /** For DownloadManager requests against auth-only raw-file routes (CSV template, log bundle),
     * which use their own HTTP stack and so need the session cookie attached by hand. */
    fun cookieHeader(): String? = cookieJar.cookieHeader(host)

    suspend fun login(code: String): ApiResult<Unit> =
        postJson(LOGIN_PATH, JSONObject().put("code", code)).map { }

    suspend fun logout(): ApiResult<Unit> =
        postJson("/api/v1/logout", JSONObject()).map { }.also { cookieJar.clear() }

    /** True/false when the device answered; null when it could not be reached (timeout, 5xx),
     * which says nothing about whether the session is still valid. */
    suspend fun isAuthenticated(): Boolean? =
        when (val result = get("/api/v1/session")) {
            is ApiResult.Success -> result.value.optBoolean("authenticated", false)
            is ApiResult.Failure -> null
        }

    /** For the few calls where the device itself waits on the network (e.g. listing the official
     * scripts, up to 15 s on its side), the app must wait longer than the device does. */
    private val slowClient = client.newBuilder().readTimeout(40, TimeUnit.SECONDS).build()

    suspend fun get(path: String, slow: Boolean = false): ApiResult<JSONObject> = execute(
        Request.Builder().url(baseUrl + path).header(APP_HEADER_NAME, APP_HEADER_VALUE).get(),
        if (slow) slowClient else client,
    )

    suspend fun postJson(path: String, body: JSONObject): ApiResult<JSONObject> = execute(
        Request.Builder().url(baseUrl + path)
            .header(APP_HEADER_NAME, APP_HEADER_VALUE)
            .post(body.toString().toRequestBody(JSON_MEDIA_TYPE)),
    )

    suspend fun postEmpty(path: String): ApiResult<JSONObject> = execute(
        Request.Builder().url(baseUrl + path)
            .header(APP_HEADER_NAME, APP_HEADER_VALUE)
            .post(ByteArray(0).toRequestBody(null)),
    )

    suspend fun postMultipartFile(
        path: String,
        partName: String,
        fileName: String,
        bytes: ByteArray,
        mediaType: String = "text/csv",
        extraFields: Map<String, String> = emptyMap(),
    ): ApiResult<JSONObject> {
        val builder = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart(partName, fileName, bytes.toRequestBody(mediaType.toMediaType()))
        extraFields.forEach { (name, value) -> builder.addFormDataPart(name, value) }
        return execute(
            Request.Builder().url(baseUrl + path).header(APP_HEADER_NAME, APP_HEADER_VALUE).post(builder.build()),
        )
    }

    private suspend fun execute(request: Request.Builder, http: OkHttpClient = client): ApiResult<JSONObject> =
        withContext(Dispatchers.IO) {
            val built = request.build()
            val response: Response = try {
                http.newCall(built).execute()
            } catch (e: IOException) {
                return@withContext ApiResult.Failure(e.message ?: "Network error")
            }
            response.use {
                val text = try {
                    it.body?.string().orEmpty()
                } catch (e: IOException) {
                    return@withContext ApiResult.Failure(e.message ?: "Network error")
                }
                val json = try {
                    if (text.isBlank()) JSONObject() else JSONObject(text)
                } catch (e: Exception) {
                    null
                }
                if (it.isSuccessful) {
                    if (json != null) ApiResult.Success(json)
                    else ApiResult.Failure("Unexpected response", it.code)
                } else {
                    if (it.code == 401) {
                        cookieJar.clear()
                        if (built.url.encodedPath != LOGIN_PATH) {
                            Handler(Looper.getMainLooper()).post { onSessionExpired?.invoke() }
                        }
                    }
                    val errorsArray = json?.optJSONArray("errors")
                    val joinedErrors = errorsArray?.let { arr ->
                        (0 until arr.length()).joinToString("\n") { i -> arr.getString(i) }
                    }?.takeIf(String::isNotBlank)
                    val message = json?.optString("error")?.takeIf(String::isNotBlank)
                        ?: joinedErrors
                        ?: "Request failed (HTTP ${it.code})"
                    ApiResult.Failure(message, it.code)
                }
            }
        }
}

/** JSON array sibling of [ApiClient.get], for endpoints whose top-level JSON errors are read
 * from the same object shape but whose payload of interest is nested under a key handled by
 * the caller (every /api/v1 route here returns a JSON object, so this is just a helper for
 * pulling an array field out safely). */
fun JSONObject.optJSONArrayOrEmpty(key: String): JSONArray = optJSONArray(key) ?: JSONArray()
