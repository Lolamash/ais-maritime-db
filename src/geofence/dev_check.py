from src.geofence.query import query_violations

wkt = "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))"
print(query_violations(wkt))
