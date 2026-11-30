package com.japysoft.japyscope.data.api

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

/** Matches webui/app.py's ANDROID_API_HEADER / ANDROID_API_HEADER_VALUE. */
private const val APP_HEADER_NAME = "X-Japyscope-App"
private const val APP_HEADER_VALUE = "android"

private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

sealed interface ApiResult<out T> {
    data class Success<T>(val value: T) : ApiResult<T>
    data class Failure(val message: String, val httpStatus: Int? = null) : ApiResult<Nothing>
}

inline fun <T, R> ApiResult<T>.map(transform: (T) -> R): ApiResult<R> = when (this) {
    is ApiResult.Success -> ApiResult.Success(transform(value))
    is ApiResult.Failure -> this
}

/** In-memory-only cookie jar: a fresh app process means a fresh login, which matches the
 * one-time, 10-minute access code this app's companion webui issues for pairing. */
private class InMemoryCookieJar : CookieJar {
    private val store = mutableMapOf<String, List<Cookie>>()

    @Synchronized
    override fun saveFromResponse(url: HttpUrl, cookies: List<Cookie>) {
        store[url.host] = cookies
    }

    @Synchronized
    override fun loadForRequest(url: HttpUrl): List<Cookie> = store[url.host] ?: emptyList()

    @Synchronized
    fun cookieHeader(host: String): String? =
        store[host]?.takeIf { it.isNotEmpty() }?.joinToString("; ") { "${it.name}=${it.value}" }
}

/**
 * Talks to a JapyScope device's JSON API (webui/app.py's `/api/v1` routes). One instance per
 * connected device; its cookie jar carries the login session for every call made through it.
 */
class ApiClient(private val host: String, port: Int) {

    val baseUrl: String = "http://$host:$port"
    private val cookieJar = InMemoryCookieJar()
    private val client = OkHttpClient.Builder()
        .cookieJar(cookieJar)
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()

    /** For DownloadManager requests against auth-only raw-file routes (CSV template, log bundle),
     * which use their own HTTP stack and so need the session cookie attached by hand. */
    fun cookieHeader(): String? = cookieJar.cookieHeader(host)

    suspend fun login(code: String): ApiResult<Unit> =
        postJson("/api/v1/login", JSONObject().put("code", code)).map { }

    suspend fun logout(): ApiResult<Unit> = postJson("/api/v1/logout", JSONObject()).map { }

    suspend fun isAuthenticated(): Boolean =
        when (val result = get("/api/v1/session")) {
            is ApiResult.Success -> result.value.optBoolean("authenticated", false)
            is ApiResult.Failure -> false
        }

    suspend fun get(path: String): ApiResult<JSONObject> = execute(
        Request.Builder().url(baseUrl + path).header(APP_HEADER_NAME, APP_HEADER_VALUE).get(),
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
    ): ApiResult<JSONObject> {
        val body = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart(partName, fileName, bytes.toRequestBody(mediaType.toMediaType()))
            .build()
        return execute(
            Request.Builder().url(baseUrl + path).header(APP_HEADER_NAME, APP_HEADER_VALUE).post(body),
        )
    }

    private suspend fun execute(request: Request.Builder): ApiResult<JSONObject> =
        withContext(Dispatchers.IO) {
            val response: Response = try {
                client.newCall(request.build()).execute()
            } catch (e: IOException) {
                return@withContext ApiResult.Failure(e.message ?: "Network error")
            }
            response.use {
                val text = it.body?.string().orEmpty()
                val json = try {
                    if (text.isBlank()) JSONObject() else JSONObject(text)
                } catch (e: Exception) {
                    null
                }
                if (it.isSuccessful) {
                    if (json != null) ApiResult.Success(json)
                    else ApiResult.Failure("Unexpected response", it.code)
                } else {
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
