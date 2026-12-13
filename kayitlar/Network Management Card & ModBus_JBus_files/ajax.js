/**
* AJAX exchange Javascript Library
*
* @copyright 2004-2006 MGE UPS SYSTEMS
* @author Luc DESCOTILS
* @(#) $Id: ajax.js,v 1.5.8.1 2007/09/24 09:14:08 gmz Exp $
*/
function AJAXRequest()
{
var requestObject = getHTTPObject();
/**
* Implement AJAX GET Request
*/
this.getHTTP = function(url)
{
// Create asynchronous GET request
requestObject.open("GET", url, true);
// AJAX Callback Function
requestObject.onreadystatechange = onReadyStateChange;
requestObject.send(null);
}
/**
* Implement AJAX POST Request
*/
this.postHTTP = function(url, content)
{
// Create asynchronous POST request
requestObject.open("POST", url, true);
// AJAX Callback Function
requestObject.onreadystatechange = onReadyStateChange;
// Send request
requestObject.setRequestHeader("Method", "POST " + url + " HTTP/1.1");
requestObject.setRequestHeader("Content-Type", "application/text");
requestObject.send(content);
}
/**
* Browser independant XMLHttpRequest object creation
*/
function getHTTPObject()
{
requestObject = false;
/* Compatible browsers */
if(typeof XMLHttpRequest != "undefined")
{
try {requestObject = new XMLHttpRequest();}
catch(e) {requestObject = false;}
}
if(!requestObject)
{
/* IE */
try {requestObject = new ActiveXObject("Microsoft.XMLHTTP");}
catch(e)
{
try {requestObject = new ActiveXObject("Msxml2.XMLHTTP");}
catch(E) {requestObject = false;}
}
}
if(!requestObject) return false;
return requestObject;
}
function onReadyStateChange()
{
if(requestObject.readyState == 4) // 4 : Complete state
{
if(requestObject.status == 200) // 200 : HTTP / OK
{
if(requestObject.responseText != "")
{
try
{
eval(requestObject.responseText);
if(typeof(console) != "undefined") console.log(requestObject.responseText);
}
catch(e)
{
if(typeof(console) != "undefined")
{
console.log(
"Javascript: Error while executing DHTML:\n"
+ "Message: " + e.message + "\n"
+ "Stack:\n" + e.stack + "\n"
);
}
}
}
}
requestObject.abort();
}
else if(requestObject.readyState == 0) // 0 : error
{
alert("requestObject.readyState == 0");
}
}
}
