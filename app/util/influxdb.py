import logging
from datetime import datetime, timezone
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS


def get_bucket_from_sensor(prefix, sensor) -> str:
    return f"{prefix}_{sensor}"


def write_to_influx(client, influx_org, bucket, measurement_name, tags, fields):
    write_api = client.write_api(write_options=SYNCHRONOUS)
    point = Point(measurement_name).time(datetime.now(timezone.utc), WritePrecision.MS)
    for tag, value in tags.items():
        point = point.tag(tag, value)
    for field, value in fields.items():
        point = point.field(field, value)
    if not point._fields:
        logging.warning(f"Failed to write data: No data for Measurement '{measurement_name}'.")
        return
    try:
        write_api.write(bucket=bucket, org=influx_org, record=point)
        logging.debug(f"Wrote data to {bucket}: {point.to_line_protocol()}")
    except Exception as e:
        logging.error(f"Error when writing to InfluxDB: {e}")


def rename_db(client, org, old_bucket_name, new_bucket_name):
    buckets_api = client.buckets_api()
    query_api = client.query_api()
    
    # Create a new bucket
    print(f"Creating new bucket: {new_bucket_name}")
    try:
        buckets_api.create_bucket(bucket_name=new_bucket_name, org=org)
    except Exception as e:
        print(f"Bucket creation failed: {e}")
    
    # Copy data from the old bucket to the new bucket
    # We need to construct a query to select data from the old bucket
    query = f'''
        from(bucket: "{old_bucket_name}") 
            |> range(start: 0)
            |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")
        '''
    print(f"Querying data from {old_bucket_name}...")
    data = query_api.query_data_frame(query)
    if data is not None and not data.empty:
        print(f"Found {len(data)} records. Writing to new bucket {new_bucket_name}...")
        write_api = client.write_api(write_options=client._write_api_options)
        write_api.write(bucket=new_bucket_name, record=data)
        print("Data successfully migrated.")
    else:
        print("No data found to migrate.")
    
    
    # Delete the old bucket
    print(f"Deleting old bucket: {old_bucket_name}")
    buckets_api.delete_bucket(old_bucket_name, org=org)
