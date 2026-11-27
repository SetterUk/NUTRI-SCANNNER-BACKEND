package com.example.healthheatv2.data

import com.example.healthheatv2.network.ApiService
import com.example.healthheatv2.network.FoodResponse
import com.example.healthheatv2.network.RetrofitClient
import com.google.gson.Gson
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.lang.reflect.Proxy

/**
 * Cloud history rows are general reviews (no allergy check). They must never replace a saved
 * personal result, and a product only known from the cloud must be re-checked when opened.
 */
class ProductRepositoryTest {

    private class FakeDao : ProductDao {
        val rows = linkedMapOf<String, ProductCacheEntity>()
        override suspend fun getProduct(barcode: String) = rows[barcode]
        override suspend fun getSearchHistory() = rows.values.sortedByDescending { it.scannedAt }.take(100)
        override suspend fun insertProduct(product: ProductCacheEntity) { rows[product.barcode] = product }
        override suspend fun cleanupOldEntries() {}
        override suspend fun markAllStale() { rows.replaceAll { _, r -> r.copy(stale = true) } }
        override suspend fun deleteProduct(barcode: String) { rows.remove(barcode) }
        override suspend fun deleteAll() = rows.clear()
    }

    private fun food(barcode: String, extra: String = "") = Gson().fromJson(
        """{"barcode":"$barcode","name":"P$barcode","verdict":"GREAT","health_score":85$extra}""",
        FoodResponse::class.java
    )

    private var scans = 0
    private var offline = false
    private var history: List<FoodResponse> = emptyList()

    private val api = Proxy.newProxyInstance(
        ApiService::class.java.classLoader, arrayOf(ApiService::class.java)
    ) { _, method, args ->
        when (method.name) {
            "getHistory" -> history
            "getFoodData" -> {
                if (offline) {
                    // Fail the coroutine like Retrofit does (a proxy can't throw a checked exception).
                    @Suppress("UNCHECKED_CAST")
                    (args!!.last() as kotlin.coroutines.Continuation<Any?>)
                        .resumeWith(Result.failure(java.io.IOException("offline")))
                    return@newProxyInstance kotlin.coroutines.intrinsics.COROUTINE_SUSPENDED
                }
                scans++
                food(args!![0] as String, ""","personal_checked":true,"personal_alerts":["Contains peanuts"]""")
            }
            else -> throw UnsupportedOperationException(method.name)
        }
    } as ApiService

    private val dao = FakeDao()
    private val repo = ProductRepository(dao, api)

    @Before fun signIn() { RetrofitClient.authToken = "token" }
    @After fun signOut() { RetrofitClient.authToken = null }

    @Test
    fun cloudHistoryNeverReplacesAPersonalResult() = runBlocking {
        val now = System.currentTimeMillis()
        dao.insertProduct(ProductCacheEntity("8901", food("8901", ""","personal_checked":true,"personal_alerts":["Contains peanuts"]"""), now - 60_000))
        history = listOf(food("8901", ""","scanned_at":"2099-01-01T00:00:00""""), food("8902"))

        repo.getSearchHistory()

        val mine = dao.rows.getValue("8901")
        assertEquals(listOf("Contains peanuts"), mine.foodResponse.personalAlerts)
        assertFalse(mine.stale)
        assertTrue("newer cloud scan moves it up", mine.scannedAt > now)
        assertTrue("cloud-only row is a general review", dao.rows.getValue("8902").stale)
    }

    @Test
    fun openingAStaleRowFetchesAFreshPersonalResult() = runBlocking {
        dao.insertProduct(ProductCacheEntity("8902", food("8902"), System.currentTimeMillis(), stale = true))

        val result = repo.getProduct("8902")

        assertEquals(1, scans)
        assertEquals(listOf("Contains peanuts"), result.personalAlerts)
        assertFalse(dao.rows.getValue("8902").stale)
    }

    @Test
    fun offlineStaleRowIsMarkedUnchecked() = runBlocking {
        dao.insertProduct(ProductCacheEntity("8902", food("8902", ""","personal_checked":true"""), System.currentTimeMillis(), stale = true))
        offline = true

        val result = repo.getProduct("8902")

        assertEquals(false, result.personalChecked)
    }

    @Test
    fun profileChangeKeepsHistoryButForcesRecheck() = runBlocking {
        dao.insertProduct(ProductCacheEntity("8901", food("8901"), System.currentTimeMillis()))

        repo.markAllStale()
        repo.getProduct("8901")

        assertEquals(1, dao.rows.size)
        assertEquals(1, scans)
    }
}
