package dev.landrop.mobile

import android.content.ClipData
import android.content.ClipDescription
import android.content.Context
import android.content.Intent
import android.net.Uri

internal fun shareFilesWithAndroid(context: Context, files: List<Uri>) {
    require(files.isNotEmpty() && files.all { it.scheme == "content" })
    val types = files.map { context.contentResolver.getType(it) ?: "application/octet-stream" }
    val primaryTypes = types.map { it.substringBefore('/') }.distinct()
    val mimeType = when {
        types.distinct().size == 1 -> types.first()
        primaryTypes.size == 1 -> "${primaryTypes.first()}/*"
        else -> "*/*"
    }
    val streams = ClipData(ClipDescription("Files", arrayOf(mimeType)), ClipData.Item(files.first()))
    files.drop(1).forEach { streams.addItem(ClipData.Item(it)) }

    val send = Intent(if (files.size == 1) Intent.ACTION_SEND else Intent.ACTION_SEND_MULTIPLE).apply {
        type = mimeType
        clipData = streams
        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        if (files.size == 1) {
            putExtra(Intent.EXTRA_STREAM, files.first())
        } else {
            putParcelableArrayListExtra(Intent.EXTRA_STREAM, ArrayList(files))
        }
    }
    context.startActivity(Intent.createChooser(send, null))
}
