plugins {
    id("com.android.application") version "8.11.2" apply false
    id("org.jetbrains.kotlin.android") version "2.0.21" apply false
}

// Optional: DELTABOX_ANDROID_BUILD moves every project's build directory elsewhere.  The workstation workflow
// (tools/guarded_build.py) leaves it unset, so Gradle's project-local defaults apply.
System.getenv("DELTABOX_ANDROID_BUILD")?.let { out ->
    allprojects { layout.buildDirectory.set(file("$out/${project.name}")) }
}
