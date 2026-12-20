package com.japysoft.japyscope.data

import android.app.DownloadManager
import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.widget.Toast
import com.japysoft.japyscope.data.api.JapyRepository

/**
 * Downloads an auth-only raw-file route (CSV import template, diagnostics log bundle) through
 * [DownloadManager], which has its own HTTP stack and so needs the session cookie [repository]
 * holds attached by hand -- mirrors the old WebView wrapper's enqueueDownload().
 */
fun enqueueAuthenticatedDownload(context: Context, repository: JapyRepository, path: String, fileName: String) {
    val request = DownloadManager.Request(Uri.parse(repository.baseUrl + path)).apply {
        repository.cookieHeader()?.let { addRequestHeader("Cookie", it) }
        setTitle(fileName)
        setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
        // Public Downloads needs WRITE_EXTERNAL_STORAGE below API 29; the app-specific dir never does.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fileName)
        } else {
            // DownloadManager fails with ERROR_FILE_ALREADY_EXISTS for an explicit destination
            // that exists, so a second export of the same name would silently never arrive.
            context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)?.let { dir ->
                java.io.File(dir, fileName).takeIf { it.exists() }?.delete()
            }
            setDestinationInExternalFilesDir(context, Environment.DIRECTORY_DOWNLOADS, fileName)
        }
    }
    try {
        context.getSystemService(DownloadManager::class.java).enqueue(request)
        Toast.makeText(context, "Downloading $fileName", Toast.LENGTH_SHORT).show()
    } catch (e: Exception) {
        Toast.makeText(context, "Could not download $fileName", Toast.LENGTH_SHORT).show()
    }
}
