from django.urls import path
from monitoring.views import ingest,health,health_ready,openapi,docs
urlpatterns=[path('health/',health),path('health/ready/',health_ready),path('api/v1/ingest/',ingest),path('api/openapi.json',openapi),path('api/docs/',docs)]
