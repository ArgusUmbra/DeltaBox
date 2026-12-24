// Delta Box Android (M1: dual RTL-SDR V3 bring-up).  Separate from the Python / Windows implementation.
pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {
        google()
        mavenCentral()
    }
}
rootProject.name = "deltabox-android"
include(":app")
