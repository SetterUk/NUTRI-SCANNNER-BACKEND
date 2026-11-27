package com.example.healthheatv2.ui.screens

import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.Edit
import androidx.compose.material.icons.filled.Person
import androidx.compose.foundation.BorderStroke
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.google.firebase.auth.FirebaseAuth
import com.example.healthheatv2.ui.theme.AppColors
import com.example.healthheatv2.ui.theme.LocalAppColors
import com.example.healthheatv2.ui.viewmodel.AuthViewModel
import com.example.healthheatv2.mapNetworkProfileToLocal
import com.example.healthheatv2.utils.PdfUtil
import kotlinx.coroutines.launch
import com.example.healthheatv2.network.RetrofitClient

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ProfileScreen(
    authViewModel: AuthViewModel,
    onBackClick: () -> Unit,
    onAccountDeleted: () -> Unit = {}
) {
    val colors = LocalAppColors.current
    val context = LocalContext.current
    val coroutineScope = rememberCoroutineScope()

    val userProfile by authViewModel.userProfile.collectAsState()

    var preferredName by remember { mutableStateOf(userProfile?.preferredName ?: "") }
    var age by remember { mutableStateOf(userProfile?.age?.toString() ?: "") }
    var weight by remember { mutableStateOf(userProfile?.weightKg?.toString() ?: "") }
    var height by remember { mutableStateOf(userProfile?.height?.toString() ?: "") }
    var allergies by remember { mutableStateOf(userProfile?.allergies?.joinToString(", ") ?: "") }
    var medicalReports by remember { mutableStateOf(userProfile?.medicalReports ?: "") }
    // Canonical goal key + condition keys (older profiles stored free text; the normalizer reads both).
    var healthGoals by remember { mutableStateOf(com.example.healthheatv2.services.ProfileNormalizer.goal(userProfile?.healthGoals, userProfile?.dietaryPreferences)) }
    var selectedConditions by remember {
        mutableStateOf(com.example.healthheatv2.services.ProfileNormalizer.healthTags(userProfile?.healthTags, userProfile?.dietaryPreferences, userProfile?.healthGoals).toSet())
    }
    var selectedDiet by remember { mutableStateOf(userProfile?.dietaryPreferences.takeIf { !it.isNullOrBlank() } ?: "None") }
    var gender by remember { mutableStateOf(userProfile?.gender ?: "Prefer not to say") }
    var activityLevel by remember { mutableStateOf(userProfile?.activityLevel ?: "Prefer not to say") }

    var isEditing by remember { mutableStateOf(false) }
    var isSaving by remember { mutableStateOf(false) }
    var saveMessage by remember { mutableStateOf<String?>(null) }
    var isSuccessMessage by remember { mutableStateOf(true) }

    val pdfLauncher = rememberLauncherForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri != null) {
            coroutineScope.launch {
                val text = PdfUtil.extractTextFromPdf(context, uri)
                if (text.isNotBlank()) {
                    medicalReports = if (medicalReports.isBlank()) text else "$medicalReports\n\n$text"
                } else {
                    saveMessage = "Failed: Could not extract text from PDF."
                }
            }
        }
    }

    val currentUser = remember {
        try {
            FirebaseAuth.getInstance().currentUser
        } catch (e: Exception) {
            null
        }
    }
    val photoUrl = currentUser?.photoUrl
    val email = currentUser?.email
    val displayName = currentUser?.displayName

    val diets = listOf("None", "Vegetarian", "Eggitarian", "Jain", "Vegan", "Keto", "Gluten-Free")
    val genders = listOf("Prefer not to say", "Female", "Male", "Non-binary", "Other")
    val activityLevels = listOf("Prefer not to say", "Sedentary", "Lightly Active", "Moderately Active", "Very Active", "Extra Active")

    LaunchedEffect(userProfile) {
        userProfile?.let { profile ->
            preferredName = profile.preferredName ?: ""
            age = profile.age?.toString() ?: ""
            weight = profile.weightKg?.toString() ?: ""
            height = profile.height?.toString() ?: ""
            allergies = profile.allergies?.joinToString(", ") ?: ""
            medicalReports = profile.medicalReports ?: ""
            healthGoals = com.example.healthheatv2.services.ProfileNormalizer.goal(profile.healthGoals, profile.dietaryPreferences)
            selectedConditions = com.example.healthheatv2.services.ProfileNormalizer.healthTags(profile.healthTags, profile.dietaryPreferences, profile.healthGoals).toSet()
            selectedDiet = profile.dietaryPreferences.takeIf { !it.isNullOrBlank() && it in diets } ?: "None"
            gender = profile.gender ?: "Prefer not to say"
            activityLevel = profile.activityLevel ?: "Prefer not to say"
            isEditing = false
        }
    }

    val fields = listOf(
        age.takeIf { it.isNotBlank() },
        weight.takeIf { it.isNotBlank() },
        height.takeIf { it.isNotBlank() },
        selectedDiet.takeIf { it != "None" && it.isNotBlank() },
        allergies.takeIf { it.isNotBlank() },
        healthGoals.takeIf { it.isNotBlank() },
        gender.takeIf { it != "Prefer not to say" },
        activityLevel.takeIf { it != "Prefer not to say" }
    )
    val filledCount = fields.count { it != null }
    val completionPercentage = if (fields.isNotEmpty()) filledCount.toFloat() / fields.size else 0f

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(colors.background)
    ) {
        Column(modifier = Modifier.fillMaxSize()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .statusBarsPadding()
                    .padding(horizontal = 16.dp, vertical = 12.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                IconButton(onClick = onBackClick) {
                    Icon(Icons.Filled.ArrowBack, contentDescription = "Back", tint = colors.textPrimary)
                }
                Text(
                    text = "Health Profile",
                    color = colors.textPrimary,
                    fontSize = 20.sp,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier
                        .padding(start = 8.dp)
                        .weight(1f)
                )
                if (isEditing) {
                    TextButton(onClick = {
                        userProfile?.let { profile ->
                            age = profile.age?.toString() ?: ""
                            weight = profile.weightKg?.toString() ?: ""
                            height = profile.height?.toString() ?: ""
                            allergies = profile.allergies?.joinToString(", ") ?: ""
                            healthGoals = com.example.healthheatv2.services.ProfileNormalizer.goal(profile.healthGoals, profile.dietaryPreferences)
                            selectedConditions = com.example.healthheatv2.services.ProfileNormalizer.healthTags(profile.healthTags, profile.dietaryPreferences, profile.healthGoals).toSet()
                            selectedDiet = profile.dietaryPreferences.takeIf { !it.isNullOrBlank() && it in diets } ?: "None"
                        }
                        saveMessage = null
                        isEditing = false
                    }) {
                        Text("Cancel", color = colors.textSecondary, fontSize = 14.sp)
                    }
                } else {
                    IconButton(onClick = { isEditing = true }) {
                        Icon(Icons.Filled.Edit, contentDescription = "Edit Profile", tint = colors.accentGreen)
                    }
                }
            }

            Column(
                modifier = Modifier
                    .padding(horizontal = 24.dp)
                    .weight(1f)
                    .verticalScroll(rememberScrollState())
            ) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(16.dp))
                        .background(colors.card)
                        .border(1.dp, colors.border, RoundedCornerShape(16.dp))
                        .padding(16.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Box(
                        modifier = Modifier
                            .size(52.dp)
                            .clip(CircleShape)
                            .background(colors.surface)
                            .border(1.5.dp, colors.accentGreen, CircleShape),
                        contentAlignment = Alignment.Center
                    ) {
                        if (photoUrl != null) {
                            AsyncImage(
                                model = photoUrl,
                                contentDescription = "Profile Photo",
                                modifier = Modifier.size(52.dp).clip(CircleShape)
                            )
                        } else {
                            Icon(
                                Icons.Filled.Person,
                                contentDescription = "Profile",
                                tint = colors.textSecondary,
                                modifier = Modifier.size(28.dp)
                            )
                        }
                    }
                    Spacer(modifier = Modifier.width(16.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = displayName ?: preferredName.takeIf { it.isNotBlank() } ?: "Healthy User",
                            color = colors.textPrimary,
                            fontSize = 17.sp,
                            fontWeight = FontWeight.Bold
                        )
                        if (!email.isNullOrBlank()) {
                            Text(
                                text = email,
                                color = colors.textSecondary,
                                fontSize = 13.sp
                            )
                        }
                    }
                }

                Spacer(modifier = Modifier.height(16.dp))
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text("Profile Completion", color = colors.textPrimary, fontWeight = FontWeight.Bold)
                    Text("${(completionPercentage * 100).toInt()}%", color = colors.accentGreen, fontWeight = FontWeight.Bold)
                }
                Spacer(modifier = Modifier.height(8.dp))
                LinearProgressIndicator(
                    progress = { completionPercentage },
                    modifier = Modifier.fillMaxWidth().height(8.dp).clip(RoundedCornerShape(4.dp)),
                    color = colors.accentGreen,
                    trackColor = colors.card
                )

                Spacer(modifier = Modifier.height(32.dp))

                Text(
                    text = "Personalize Your AI Nutritionist",
                    color = colors.textPrimary,
                    fontSize = 22.sp,
                    fontWeight = FontWeight.Bold
                )
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = "The AI will tailor its verdicts specifically to your health goals, allergies, and metrics.",
                    color = colors.textSecondary,
                    fontSize = 15.sp,
                    lineHeight = 22.sp
                )

                Spacer(modifier = Modifier.height(24.dp))

                if (isEditing) {
                    // ── EDIT MODE ─────────────────────────────────────────────

                    OutlinedTextField(
                        value = preferredName,
                        onValueChange = { preferredName = it },
                        label = { Text("Your Name") },
                        placeholder = { Text("What should we call you?") },
                        modifier = Modifier.fillMaxWidth(),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = colors.accentGreen,
                            unfocusedBorderColor = colors.border,
                            focusedTextColor = colors.textPrimary,
                            unfocusedTextColor = colors.textPrimary,
                            cursorColor = colors.accentGreen
                        ),
                        shape = RoundedCornerShape(12.dp)
                    )

                    Spacer(modifier = Modifier.height(16.dp))

                    OutlinedTextField(
                        value = age,
                        onValueChange = { age = it },
                        label = { Text("Age") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        modifier = Modifier.fillMaxWidth(),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = colors.accentGreen,
                            unfocusedBorderColor = colors.border,
                            focusedTextColor = colors.textPrimary,
                            unfocusedTextColor = colors.textPrimary,
                            cursorColor = colors.accentGreen
                        ),
                        shape = RoundedCornerShape(12.dp)
                    )

                    Spacer(modifier = Modifier.height(16.dp))
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(16.dp)) {
                        OutlinedTextField(
                            value = height,
                            onValueChange = { height = it },
                            label = { Text("Height (cm)") },
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                            modifier = Modifier.weight(1f),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = colors.accentGreen,
                                unfocusedBorderColor = colors.border,
                                focusedTextColor = colors.textPrimary,
                                unfocusedTextColor = colors.textPrimary,
                                cursorColor = colors.accentGreen
                            ),
                            shape = RoundedCornerShape(12.dp)
                        )
                        OutlinedTextField(
                            value = weight,
                            onValueChange = { weight = it },
                            label = { Text("Weight (kg)") },
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                            modifier = Modifier.weight(1f),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = colors.accentGreen,
                                unfocusedBorderColor = colors.border,
                                focusedTextColor = colors.textPrimary,
                                unfocusedTextColor = colors.textPrimary,
                                cursorColor = colors.accentGreen
                            ),
                            shape = RoundedCornerShape(12.dp)
                        )
                    }

                    Spacer(modifier = Modifier.height(16.dp))
                    OutlinedTextField(
                        value = allergies,
                        onValueChange = { allergies = it },
                        label = { Text("Allergies (comma separated, e.g. Peanuts, Dairy)") },
                        placeholder = { Text("Separate multiple allergies with commas") },
                        modifier = Modifier.fillMaxWidth(),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = colors.accentGreen,
                            unfocusedBorderColor = colors.border,
                            focusedTextColor = colors.textPrimary,
                            unfocusedTextColor = colors.textPrimary,
                            cursorColor = colors.accentGreen
                        ),
                        shape = RoundedCornerShape(12.dp)
                    )

                    Spacer(modifier = Modifier.height(16.dp))
                    Text(
                        text = "Gender",
                        color = colors.textPrimary,
                        fontSize = 16.sp,
                        fontWeight = FontWeight.Bold
                    )
                    Spacer(modifier = Modifier.height(12.dp))
                    genders.forEach { option ->
                        val selected = gender == option
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(12.dp))
                                .background(if (selected) colors.accentGreen.copy(alpha = 0.15f) else colors.card)
                                .clickable { gender = option }
                                .padding(14.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Text(
                                text = option,
                                color = if (selected) colors.accentGreen else colors.textPrimary,
                                fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal,
                                fontSize = 16.sp
                            )
                            if (selected) {
                                Icon(Icons.Filled.Check, contentDescription = null, tint = colors.accentGreen)
                            }
                        }
                        Spacer(modifier = Modifier.height(8.dp))
                    }

                    Spacer(modifier = Modifier.height(16.dp))
                    Text(
                        text = "Activity Level",
                        color = colors.textPrimary,
                        fontSize = 16.sp,
                        fontWeight = FontWeight.Bold
                    )
                    Spacer(modifier = Modifier.height(12.dp))
                    activityLevels.forEach { option ->
                        val selected = activityLevel == option
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(12.dp))
                                .background(if (selected) colors.accentGreen.copy(alpha = 0.15f) else colors.card)
                                .clickable { activityLevel = option }
                                .padding(14.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Text(
                                text = option,
                                color = if (selected) colors.accentGreen else colors.textPrimary,
                                fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal,
                                fontSize = 16.sp
                            )
                            if (selected) {
                                Icon(Icons.Filled.Check, contentDescription = null, tint = colors.accentGreen)
                            }
                        }
                        Spacer(modifier = Modifier.height(8.dp))
                    }

                    Spacer(modifier = Modifier.height(16.dp))
                    com.example.healthheatv2.ui.components.GoalConditionPicker(
                        selectedGoal = healthGoals,
                        onGoalChange = { healthGoals = it },
                        selectedConditions = selectedConditions,
                        onConditionsChange = { selectedConditions = it }
                    )

                    Spacer(modifier = Modifier.height(32.dp))
                    Text("Dietary Preference", color = colors.textPrimary, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                    Spacer(modifier = Modifier.height(16.dp))

                    diets.forEach { diet ->
                        val isSelected = selectedDiet == diet
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(vertical = 6.dp)
                                .clip(RoundedCornerShape(12.dp))
                                .background(if (isSelected) colors.accentGreen.copy(alpha = 0.15f) else colors.card)
                                .clickable { selectedDiet = diet }
                                .padding(16.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Text(
                                text = diet,
                                color = if (isSelected) colors.accentGreen else colors.textPrimary,
                                fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Normal,
                                fontSize = 16.sp
                            )
                            if (isSelected) {
                                Icon(Icons.Filled.Check, contentDescription = "Selected", tint = colors.accentGreen)
                            }
                        }
                    }

                    Spacer(modifier = Modifier.height(24.dp))
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text("Medical Reports (Optional)", color = colors.textPrimary, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                        TextButton(onClick = { pdfLauncher.launch("application/pdf") }) {
                            Text("Upload PDF", color = colors.accentBlue, fontWeight = FontWeight.Bold)
                        }
                    }
                    Spacer(modifier = Modifier.height(8.dp))
                    OutlinedTextField(
                        value = medicalReports,
                        onValueChange = { medicalReports = it },
                        label = { Text("Paste or Upload Doctor's Notes / Blood Test Results") },
                        modifier = Modifier.fillMaxWidth().height(130.dp),
                        maxLines = 6,
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = colors.accentBlue,
                            unfocusedBorderColor = colors.border,
                            focusedTextColor = colors.textPrimary,
                            unfocusedTextColor = colors.textPrimary,
                            cursorColor = colors.accentBlue
                        ),
                        shape = RoundedCornerShape(12.dp)
                    )

                    Spacer(modifier = Modifier.height(32.dp))

                    if (saveMessage != null) {
                        Text(
                            text = saveMessage!!,
                            color = if (saveMessage!!.startsWith("Failed")) MaterialTheme.colorScheme.error else colors.accentGreen,
                            modifier = Modifier.align(Alignment.CenterHorizontally).padding(bottom = 16.dp)
                        )
                    }

                    Button(
                        onClick = {
                            coroutineScope.launch {
                                isSaving = true
                                saveMessage = null
                                try {
                                    val profileData = mutableMapOf<String, Any>()
                                    if (preferredName.isNotBlank()) profileData["preferred_name"] = preferredName
                                    profileData["dietary_preferences"] = if (selectedDiet == "None") "" else selectedDiet
                                    if (age.isNotBlank()) profileData["age"] = age.toIntOrNull() ?: 0
                                    if (height.isNotBlank()) profileData["height"] = height.toDoubleOrNull() ?: 0.0
                                    if (weight.isNotBlank()) profileData["weight_kg"] = weight.toDoubleOrNull() ?: 0.0
                                    profileData["gender"] = if (gender == "Prefer not to say") "" else gender
                                    profileData["activity_level"] = if (activityLevel == "Prefer not to say") "" else activityLevel
                                    profileData["allergies"] = if (allergies.isNotBlank())
                                        allergies.split(",").map { it.trim() }.filter { it.isNotEmpty() }
                                    else emptyList<String>()
                                    profileData["health_goals"] = healthGoals
                                    profileData["health_tags"] = selectedConditions.toList()
                                    profileData["medical_reports"] = medicalReports

                                    RetrofitClient.apiService.updateProfile(profileData)
                                    authViewModel.fetchProfile()
                                    saveMessage = "Profile updated successfully!"
                                    isEditing = false
                                } catch (e: Exception) {
                                    saveMessage = "Failed: ${e.message}"
                                } finally {
                                    isSaving = false
                                }
                            }
                        },
                        modifier = Modifier.fillMaxWidth().height(56.dp),
                        shape = RoundedCornerShape(16.dp),
                        colors = ButtonDefaults.buttonColors(containerColor = colors.accentGreen),
                        enabled = !isSaving
                    ) {
                        if (isSaving) {
                            CircularProgressIndicator(color = colors.background, modifier = Modifier.size(24.dp))
                        } else {
                            Text("Save Profile", color = colors.background, fontSize = 16.sp, fontWeight = FontWeight.Bold)
                        }
                    }

                } else {
                    // ── VIEW MODE ──────────────────────────────────────────

                    if (preferredName.isNotBlank()) {
                        ProfileInfoCard(label = "👋 Display Name", value = preferredName, colors = colors)
                        Spacer(modifier = Modifier.height(12.dp))
                    }
                    ProfileInfoCard(label = "Age", value = if (age.isNotBlank()) "$age years" else "Not set", colors = colors)
                    Spacer(modifier = Modifier.height(12.dp))
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        Box(modifier = Modifier.weight(1f)) {
                            ProfileInfoCard(label = "Height", value = if (height.isNotBlank()) "$height cm" else "Not set", colors = colors)
                        }
                        Box(modifier = Modifier.weight(1f)) {
                            ProfileInfoCard(label = "Weight", value = if (weight.isNotBlank()) "$weight kg" else "Not set", colors = colors)
                        }
                    }
                    Spacer(modifier = Modifier.height(12.dp))
                    ProfileInfoCard(
                        label = "Allergies",
                        value = if (allergies.isNotBlank()) allergies else "None",
                        colors = colors
                    )
                    Spacer(modifier = Modifier.height(12.dp))
                    ProfileInfoCard(
                        label = "Goal & Conditions",
                        value = buildString {
                            append(com.example.healthheatv2.services.ProfileNormalizer.GOAL_OPTIONS.firstOrNull { it.first == healthGoals }?.second ?: "Eat healthier")
                            val labels = com.example.healthheatv2.services.ProfileNormalizer.CONDITION_OPTIONS.filter { it.first in selectedConditions }.map { it.second }
                            if (labels.isNotEmpty()) append(" · " + labels.joinToString(", "))
                        },
                        colors = colors
                    )
                    Spacer(modifier = Modifier.height(12.dp))
                    ProfileInfoCard(
                        label = "Gender",
                        value = if (gender != "Prefer not to say") gender else "Not set",
                        colors = colors
                    )
                    Spacer(modifier = Modifier.height(12.dp))
                    ProfileInfoCard(
                        label = "Activity Level",
                        value = if (activityLevel != "Prefer not to say") activityLevel else "Not set",
                        colors = colors
                    )
                    Spacer(modifier = Modifier.height(12.dp))
                    ProfileInfoCard(
                        label = "Medical Reports",
                        value = if (medicalReports.isNotBlank()) {
                            medicalReports.take(120) + if (medicalReports.length > 120) "..." else ""
                        } else "None uploaded (tap Edit to upload PDF)",
                        colors = colors
                    )
                    Spacer(modifier = Modifier.height(24.dp))
                    Text("Dietary Preference", color = colors.textPrimary, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                    Spacer(modifier = Modifier.height(12.dp))
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(12.dp))
                            .background(colors.accentGreen.copy(alpha = 0.12f))
                            .padding(16.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Text(
                            text = if (selectedDiet == "None" || selectedDiet.isBlank()) "No preference set" else selectedDiet,
                            color = colors.accentGreen,
                            fontWeight = FontWeight.Bold,
                            fontSize = 16.sp
                        )
                        if (selectedDiet != "None" && selectedDiet.isNotBlank()) {
                            Icon(Icons.Filled.Check, contentDescription = null, tint = colors.accentGreen)
                        }
                    }

                    Spacer(modifier = Modifier.height(32.dp))
                    Text("Calculated Targets", color = colors.textPrimary, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                    Spacer(modifier = Modifier.height(8.dp))
                    Text(
                        text = "Based on your metrics, here are your personalized daily targets.",
                        color = colors.textSecondary,
                        fontSize = 14.sp
                    )
                    Spacer(modifier = Modifier.height(16.dp))

                    val mappedProfile = userProfile?.let { mapNetworkProfileToLocal(it) }
                    
                    val bmiStr = mappedProfile?.bmi?.let { String.format(java.util.Locale.US, "%.1f", it) } ?: "Not calculated"
                    val bmrStr = mappedProfile?.bmr?.let { "${it.toInt()} kcal/day" } ?: "Not calculated"
                    val tdeeStr = mappedProfile?.tdee?.let { "${it.toInt()} kcal/day" } ?: "Not calculated"
                    val calStr = mappedProfile?.dailyCalories?.let { "${it.toInt()} kcal/day" } ?: "Not calculated"

                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        Box(modifier = Modifier.weight(1f)) {
                            ProfileInfoCard(label = "Current BMI", value = bmiStr, colors = colors)
                        }
                        Box(modifier = Modifier.weight(1f)) {
                            ProfileInfoCard(label = "Basal Metabolic Rate (BMR)", value = bmrStr, colors = colors)
                        }
                    }
                    Spacer(modifier = Modifier.height(12.dp))
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        Box(modifier = Modifier.weight(1f)) {
                            ProfileInfoCard(label = "Daily Energy (TDEE)", value = tdeeStr, colors = colors)
                        }
                        Box(modifier = Modifier.weight(1f)) {
                            ProfileInfoCard(label = "Target Calories", value = calStr, colors = colors)
                        }
                    }

                    Spacer(modifier = Modifier.height(32.dp))
                    Text("Reminders", color = colors.textPrimary, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                    Spacer(modifier = Modifier.height(8.dp))
                    com.example.healthheatv2.ui.components.ReminderSettingRow()

                    Spacer(modifier = Modifier.height(32.dp))
                    DeleteAccountSection(authViewModel = authViewModel, onAccountDeleted = onAccountDeleted)
                }

                Spacer(modifier = Modifier.height(48.dp))
            }
        }
    }
}

@Composable
private fun ProfileInfoCard(
    label: String,
    value: String,
    colors: AppColors
) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(colors.card)
            .padding(horizontal = 16.dp, vertical = 14.dp)
    ) {
        Text(
            text = label,
            color = colors.textSecondary,
            fontSize = 12.sp,
            fontWeight = FontWeight.Medium
        )
        Spacer(modifier = Modifier.height(4.dp))
        Text(
            text = value,
            color = colors.textPrimary,
            fontSize = 16.sp,
            fontWeight = FontWeight.SemiBold
        )
    }
}

@Composable
private fun DeleteAccountSection(authViewModel: AuthViewModel, onAccountDeleted: () -> Unit) {
    val colors = LocalAppColors.current
    val scope = rememberCoroutineScope()
    var showConfirm by remember { mutableStateOf(false) }
    var deleting by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }

    Column(modifier = Modifier.fillMaxWidth()) {
        Text("Account", color = colors.textPrimary, fontSize = 18.sp, fontWeight = FontWeight.Bold)
        Spacer(modifier = Modifier.height(8.dp))
        OutlinedButton(
            onClick = { showConfirm = true },
            enabled = !deleting,
            modifier = Modifier.fillMaxWidth(),
            shape = RoundedCornerShape(12.dp),
            border = BorderStroke(1.dp, colors.accentRed.copy(alpha = 0.6f))
        ) {
            if (deleting) CircularProgressIndicator(modifier = Modifier.size(18.dp), strokeWidth = 2.dp, color = colors.accentRed)
            else Text("Delete account and data", color = colors.accentRed, fontWeight = FontWeight.SemiBold)
        }
        error?.let {
            Spacer(modifier = Modifier.height(8.dp))
            Text(it, color = colors.accentRed, fontSize = 13.sp)
        }
    }

    if (showConfirm) {
        AlertDialog(
            onDismissRequest = { showConfirm = false },
            title = { Text("Delete your account?") },
            text = { Text("This permanently deletes your profile, scan history, meal logs and chat history. This cannot be undone.") },
            confirmButton = {
                TextButton(onClick = {
                    showConfirm = false
                    deleting = true
                    error = null
                    scope.launch {
                        authViewModel.deleteAccount()
                            .onSuccess { onAccountDeleted() }
                            .onFailure { error = "Couldn't delete your account. Check your connection and try again." }
                        deleting = false
                    }
                }) { Text("Delete", color = colors.accentRed) }
            },
            dismissButton = { TextButton(onClick = { showConfirm = false }) { Text("Cancel") } }
        )
    }
}
