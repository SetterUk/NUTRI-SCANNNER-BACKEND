package com.example.healthheatv2.data

import android.util.Log
import com.example.healthheatv2.network.ApiService
import com.example.healthheatv2.network.FoodResponse
import com.example.healthheatv2.network.RetrofitClient
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneOffset

class ProductRepository(
    private val productDao: ProductDao,
    private val apiService: ApiService
) {
    /**
     * Recent results come from the phone; older ones are re-fetched so improved analyses,
     * profile changes and new alternatives reach the user. A stale copy is only used when
     * the server can't be reached.
     */
    suspend fun getProduct(barcode: String): FoodResponse {
        val cached = productDao.getProduct(barcode)
        // A stale row (cloud history, or saved before a profile change) has no trustworthy
        // allergy check for this user, so it is never served as a fresh result.
        val fresh = cached != null && !cached.stale &&
            System.currentTimeMillis() - cached.scannedAt < CACHE_TTL_MS &&
            cached.foodResponse.healthScore != null
        if (fresh) {
            Log.d("REPOSITORY", "Cache hit for $barcode")
            return cached!!.foodResponse
        }

        // Offline fallback. A stale row's allergy check is missing or for an old profile, so it is
        // flagged unchecked and the product screen says so instead of implying "safe for you".
        val fallback = cached?.let { if (it.stale) it.foodResponse.copy(personalChecked = false) else it.foodResponse }
        val networkResponse = try {
            apiService.getFoodData(barcode)
        } catch (e: java.io.IOException) {
            if (fallback != null) return fallback
            throw e
        } catch (e: retrofit2.HttpException) {
            if (fallback != null && e.code() >= 500) return fallback
            throw e
        }

        // A failed analysis must not stick: the user should get a real result on the next try.
        if (networkResponse.healthScore != null) {
            productDao.insertProduct(ProductCacheEntity(barcode = barcode, foodResponse = networkResponse))
            productDao.cleanupOldEntries()
        }
        return networkResponse
    }

    /** Results are personalized (allergy alerts, alternatives), so they must not outlive the account. */
    suspend fun clearCache() = productDao.deleteAll()

    /** The profile changed: saved results were checked against the old one. */
    suspend fun markAllStale() = productDao.markAllStale()

    suspend fun contributeToDatabase(barcode: String, newName: String, newIngredients: String, imageBase64: String?) {
        try {
            if (!imageBase64.isNullOrBlank() && newIngredients.isBlank()) {
                val ocrRes = apiService.ocrProduct(
                    barcode,
                    com.example.healthheatv2.network.OcrProductRequest(imageBase64, newName.takeIf { it.isNotBlank() })
                )
                if (ocrRes.healthScore != null) {
                    // Shown in History, but re-fetched (with this user's checks) when opened.
                    productDao.insertProduct(ProductCacheEntity(barcode = barcode, foodResponse = ocrRes, stale = true))
                    return
                }
            }
            apiService.contributeProduct(
                barcode,
                com.example.healthheatv2.network.ContributeRequest(newName, newIngredients, imageBase64)
            )
        } catch (e: Exception) {
            Log.e("REPOSITORY", "Failed to contribute to backend", e)
            throw e // rethrow to be caught by ViewModel
        }

        // Wipe local cache so it fetches fresh AI analysis next time!
        productDao.deleteProduct(barcode)
    }

    suspend fun getLocalHistory(): List<ProductCacheEntity> = productDao.getSearchHistory()

    /**
     * The History list: this account's cloud scans merged into the phone's cache, so it survives
     * offline starts. Cloud rows are general reviews (no allergy/diet check, no personal
     * alternatives), so they never replace a saved personal result: a product already on the phone
     * keeps its own result, and one only known from the cloud is saved as stale, which makes
     * getProduct fetch a fresh personal result when it is opened.
     */
    suspend fun getSearchHistory(): List<ProductCacheEntity> {
        return try {
            if (RetrofitClient.authToken == null) return productDao.getSearchHistory()
            val apiHistory = apiService.getHistory()
            val local = productDao.getSearchHistory().associateBy { it.barcode }
            for (item in apiHistory) {
                val barcode = item.barcode?.takeIf { it.isNotBlank() } ?: continue
                val serverTime = parseServerTime(item.scannedAt)
                val existing = local[barcode]
                val row = if (existing != null) {
                    // Keep the personal result; only move it up if the cloud has a newer scan.
                    if (serverTime == null || serverTime <= existing.scannedAt) continue
                    existing.copy(scannedAt = serverTime)
                } else {
                    ProductCacheEntity(
                        barcode = barcode,
                        foodResponse = item,
                        scannedAt = serverTime ?: System.currentTimeMillis(),
                        stale = true
                    )
                }
                productDao.insertProduct(row)
            }
            productDao.cleanupOldEntries()
            productDao.getSearchHistory()
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            Log.e("REPOSITORY", "Failed to fetch cloud history", e)
            productDao.getSearchHistory()
        }
    }

    companion object {
        const val CACHE_TTL_MS = 12 * 60 * 60 * 1000L
    }
}

/** The backend sends naive UTC timestamps ("2026-10-12T09:30:00.123456"). */
fun parseServerTime(iso: String?): Long? {
    if (iso.isNullOrBlank()) return null
    return try {
        OffsetDateTime.parse(iso).toInstant().toEpochMilli()
    } catch (e: Exception) {
        try {
            LocalDateTime.parse(iso).toInstant(ZoneOffset.UTC).toEpochMilli()
        } catch (e: Exception) {
            null
        }
    }
}
