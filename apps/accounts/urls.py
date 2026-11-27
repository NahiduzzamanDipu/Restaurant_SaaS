from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("register/", views.register, name="register"),
    path("continue/", views.post_login, name="post_login"),
    path("account/", views.account, name="account"),
    path("switch-restaurant/", views.switch_restaurant, name="switch_restaurant"),
    path("invite/<str:token>/", views.accept_invite, name="accept_invite"),
]
